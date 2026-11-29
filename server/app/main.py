"""AIS platform: node ingest, live map and admin API."""
import asyncio
import ipaddress
import json
import logging
import os
import pathlib
import re
import signal
import socket
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, security
from .ingest import Ingestor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ais")

STATIC = pathlib.Path(__file__).parent / "static"
UDP_DEFAULT = ("0.0.0.0", 10110)
MAX_BATCH = 5000


class Hub:
    """Fans vessel updates out to every open live map."""

    def __init__(self):
        self.clients: set[asyncio.Queue] = set()

    def broadcast(self, message: dict) -> None:
        data = json.dumps(message, separators=(",", ":"))
        for q in list(self.clients):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:      # browser can't keep up: drop it, it will reconnect
                self.clients.discard(q)


class UdpFeed(asyncio.DatagramProtocol):
    """Raw NMEA from dedicated receivers. A sender is matched to a node by its source IP."""

    def __init__(self, ingestor: Ingestor):
        self.ingestor = ingestor
        self.sources: dict[str, int] = {}       # ip -> node id
        self.unknown: dict[str, list] = {}      # ip -> [first, last, datagrams]
        self.pending: dict[int, list] = {}
        self.ips: dict[int, str] = {}

    async def reload(self) -> None:
        rows = await db.pool.fetch(
            "SELECT id, udp_source FROM nodes WHERE kind = 'udp' AND enabled AND udp_source IS NOT NULL")
        self.sources = {r["udp_source"]: r["id"] for r in rows}
        for ip in list(self.unknown):
            if ip in self.sources:
                del self.unknown[ip]

    def datagram_received(self, data: bytes, addr) -> None:
        ip = addr[0]
        node_id = self.sources.get(ip)
        now = time.time()
        if node_id is None:
            if ip in self.unknown or len(self.unknown) < 50:
                u = self.unknown.setdefault(ip, [now, now, 0])
                u[1], u[2] = now, u[2] + 1
            return
        lines = data.decode("ascii", "ignore").splitlines()
        batch = self.pending.setdefault(node_id, [])
        if len(batch) < MAX_BATCH:
            batch.extend((now, ln) for ln in lines if ln.strip())
        self.ips[node_id] = ip

    async def flush_forever(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            pending, self.pending = self.pending, {}
            for node_id, items in pending.items():
                try:
                    await self.ingestor.process(node_id, items, self.ips.get(node_id))
                except Exception:
                    log.exception("UDP batch from node %s failed", node_id)


class UdpListener:
    """Owns the UDP socket so its address and port can be changed while running."""

    def __init__(self, feed: UdpFeed):
        self.feed = feed
        self.transport = None
        self.bound: tuple[str, int] | None = None
        self.error = ""

    async def bind(self, host: str, port: int) -> None:
        """Move the listener. Raises OSError (and keeps the old socket) if the new address can't be used."""
        if self.transport is not None and self.bound == (host, port):
            return
        loop = asyncio.get_running_loop()
        old, old_bound = self.transport, self.bound
        if old is not None and old_bound and old_bound[1] == port:
            old.close()                 # same port on another address: the old socket must go first
            await asyncio.sleep(0)
            old = None
        try:
            transport, _ = await loop.create_datagram_endpoint(lambda: self.feed, local_addr=(host, port))
        except OSError:
            if old is None and old_bound:      # put the previous listener back
                self.transport, _ = await loop.create_datagram_endpoint(lambda: self.feed, local_addr=old_bound)
            raise
        if old is not None:
            old.close()
        self.transport, self.bound, self.error = transport, (host, port), ""
        log.info("UDP NMEA listening on %s port %s", host, port)

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()


hub = Hub()
ingestor = Ingestor(hub)
udp = UdpFeed(ingestor)
udp_listener = UdpListener(udp)
throttle = security.LoginThrottle()


async def _every(seconds: float, fn, name: str):
    while True:
        await asyncio.sleep(seconds)
        try:
            await fn()
        except Exception:
            log.exception("%s failed", name)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.connect()
    await ingestor.reload()
    await udp.reload()
    s = await db.get_settings()
    try:
        await udp_listener.bind(s["udp_host"], int(s["udp_port"]))
    except (OSError, ValueError) as e:
        # Keep the platform up; the Settings page shows what went wrong.
        udp_listener.error = f"Could not listen on {s['udp_host']} port {s['udp_port']}: {e}"
        log.error(udp_listener.error)
        try:
            await udp_listener.bind(*UDP_DEFAULT)
        except OSError as e2:
            log.error("UDP listener is off: %s", e2)
    tasks = [
        asyncio.create_task(udp.flush_forever()),
        asyncio.create_task(_every(60, ingestor.housekeeping, "housekeeping")),
        asyncio.create_task(_every(30, udp.reload, "udp reload")),
        asyncio.create_task(_every(3600, ingestor.purge, "purge")),
    ]
    log.info("AIS platform up")
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        udp_listener.close()
        try:
            await ingestor.housekeeping()      # flush node statistics
        except Exception:
            pass
        await db.close()


app = FastAPI(title="AIS platform", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def client_ip(request: Request) -> str:
    return (request.headers.get("cf-connecting-ip")
            or (request.client.host if request.client else "unknown"))


# ---- pages ------------------------------------------------------------------

def _page(name: str):
    async def handler():
        return FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})
    return handler


for route, page in (("/", "dashboard.html"), ("/map", "map.html"), ("/login", "login.html"),
                    ("/setup", "login.html"), ("/nodes", "nodes.html"), ("/settings", "settings.html"),
                    ("/users", "users.html"), ("/account", "account.html"), ("/p/{slug}", "public.html")):
    app.add_api_route(route, _page(page), include_in_schema=False)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/healthz")
async def healthz():
    await db.pool.fetchval("SELECT 1")
    return {"ok": True}


# ---- sign-in ----------------------------------------------------------------

class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


def _session_response(request: Request, token: str) -> JSONResponse:
    resp = JSONResponse({"ok": True})
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    resp.set_cookie(security.SESSION_COOKIE, token, max_age=security.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax", secure=secure, path="/")
    return resp


@app.get("/api/state")
async def state(request: Request):
    users = await db.pool.fetchval("SELECT count(*) FROM users")
    user = await security.user_for_token(request.cookies.get(security.SESSION_COOKIE))
    return {"setup_needed": users == 0, "user": user["username"] if user else None,
            "is_admin": bool(user and user["is_admin"])}


@app.post("/api/setup")
async def setup(body: Credentials, request: Request):
    """First run only: create the administrator account."""
    if len(body.password) < 10:
        raise HTTPException(400, "Use a password of at least 10 characters")
    async with db.pool.acquire() as con:
        async with con.transaction():
            await con.execute("LOCK TABLE users IN EXCLUSIVE MODE")
            if await con.fetchval("SELECT count(*) FROM users"):
                raise HTTPException(409, "Setup has already been done")
            user_id = await con.fetchval(
                "INSERT INTO users (username, password_hash, public_slug) VALUES ($1, $2, $3) RETURNING id",
                body.username.strip().lower(), security.hash_password(body.password),
                re.sub(r"[^a-z0-9]+", "-", body.username.strip().lower()).strip("-") or "owner")
    return _session_response(request, await security.create_session(user_id))


@app.post("/api/login")
async def login(body: Credentials, request: Request):
    ip = client_ip(request)
    if throttle.blocked(ip):
        raise HTTPException(429, "Too many attempts. Wait a minute and try again.")
    row = await db.pool.fetchrow("SELECT id, password_hash FROM users WHERE lower(username) = $1",
                                body.username.strip().lower())
    if not row or not security.verify_password(body.password, row["password_hash"]):
        throttle.fail(ip)
        raise HTTPException(401, "Wrong username or password")
    throttle.clear(ip)
    await db.pool.execute("UPDATE users SET last_login = now() WHERE id = $1", row["id"])
    return _session_response(request, await security.create_session(row["id"]))


@app.post("/api/logout")
async def logout(request: Request):
    token = request.cookies.get(security.SESSION_COOKIE)
    if token:
        await db.pool.execute("DELETE FROM sessions WHERE token_hash = $1", security.sha256(token))
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(security.SESSION_COOKIE, path="/")
    return resp


# ---- node ingest ------------------------------------------------------------

@app.post("/api/ingest")
async def ingest(request: Request):
    """Called by node agents. Body: {"status": {...}, "msgs": [[epoch, "!AIVDM,..."], ...]}"""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "Node key required")
    node = await db.pool.fetchrow(
        "SELECT id, enabled FROM nodes WHERE key_hash = $1 AND kind = 'agent'", security.sha256(auth[7:].strip()))
    if not node:
        raise HTTPException(401, "Unknown node key")
    if not node["enabled"]:
        raise HTTPException(403, "This node is disabled")
    raw = await request.body()
    if len(raw) > 2_000_000:
        raise HTTPException(413, "Batch too large")
    try:
        body = json.loads(raw)
        msgs = body.get("msgs", [])
        items = [(m[0], str(m[1])) for m in msgs[:MAX_BATCH]]
        status = body.get("status")
        if not isinstance(status, dict):
            status = None
    except Exception:
        raise HTTPException(400, "Malformed batch")
    if status is not None:
        status = {k: status[k] for k in list(status)[:20]}
        if len(json.dumps(status)) > 4000:
            status = None
    accepted = await ingestor.process(node["id"], items, client_ip(request), status)
    return {"ok": True, "received": len(items), "accepted": accepted}


# ---- vessels ----------------------------------------------------------------

VESSEL_COLS = ("mmsi, kind, ais_class, name, callsign, imo, ship_type, to_bow, to_stern, to_port, "
               "to_starboard, round(draught::numeric, 1)::float8 AS draught, destination, lat, lon, "
               "round(sog::numeric, 1)::float8 AS sog, round(cog::numeric, 1)::float8 AS cog, heading, nav_status, "
               "extract(epoch FROM pos_time) AS pos_time, extract(epoch FROM last_seen) AS last_seen, "
               "last_node_id AS node_id")


def _row(r) -> dict:
    d = dict(r)
    for k in ("pos_time", "last_seen"):
        if d.get(k) is not None:
            d[k] = float(d[k])
    return d


@app.get("/api/vessels")
async def vessels(user=Depends(security.require_user)):
    s = await db.get_settings()
    rows = await db.pool.fetch(
        f"SELECT {VESSEL_COLS} FROM vessels WHERE lat IS NOT NULL "
        "AND last_seen > now() - make_interval(mins => $1) ORDER BY mmsi",
        int(float(s["vessel_timeout_min"])))
    return {
        "vessels": [_row(r) for r in rows],
        "timeout_min": float(s["vessel_timeout_min"]),
        "map": {"lat": float(s["map_lat"]), "lon": float(s["map_lon"]), "zoom": float(s["map_zoom"]),
                "charts": tile_urls(s["map_chart_url"]) if s["map_chart_url"] else [],
                "aerial": tile_urls(s["map_aerial_url"]) if s["map_aerial_url"] else [],
                "default_layer": s["map_default_layer"]},
        "now": time.time(),
    }


@app.get("/api/vessels/{mmsi}/track")
async def track(mmsi: int, hours: float = 24, user=Depends(security.require_user)):
    hours = max(0.1, min(hours, 24 * 31))
    rows = await db.pool.fetch(
        "SELECT extract(epoch FROM ts) AS t, lat, lon, round(sog::numeric, 1)::float8 AS sog FROM positions "
        "WHERE mmsi = $1 AND ts > now() - make_interval(secs => $2) ORDER BY ts LIMIT 20000",
        mmsi, hours * 3600)
    return {"mmsi": mmsi, "points": [[float(r["t"]), r["lat"], r["lon"], r["sog"]] for r in rows]}


# ---- nodes ------------------------------------------------------------------
# Administrators see and manage every node. Any other user is an owner: they see
# and manage only the nodes that belong to them.

ONLINE_S = 150      # a node heard from within this many seconds shows a green LED


class NodeIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: str = Field(default="agent", pattern="^(agent|udp)$")
    udp_source: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    enabled: bool = True
    owner_id: int | None = None       # administrators only; ignored for owners


def _clean_node(body: NodeIn) -> NodeIn:
    body.name = body.name.strip()
    if not body.name:
        raise HTTPException(400, "The node needs a name")
    if (body.lat is None) != (body.lon is None):
        raise HTTPException(400, "Give both latitude and longitude, or neither")
    if body.kind == "udp":
        try:
            body.udp_source = str(ipaddress.ip_address((body.udp_source or "").strip()))
        except ValueError:
            raise HTTPException(400, "A UDP receiver needs the IP address it sends from")
    else:
        body.udp_source = None
    return body


async def _nodes_changed():
    await ingestor.reload()
    await udp.reload()


async def _node_rows(where: str = "", *args):
    """Nodes with their last-24-hour statistics, including what hasn't been flushed yet."""
    rows = await db.pool.fetch(f"""
        SELECT n.id, n.name, n.kind, n.udp_source, n.enabled, n.lat, n.lon, n.last_ip, n.msg_total, n.status,
               n.owner_id, u.username AS owner_username, COALESCE(u.display_name, u.username) AS owner_name,
               extract(epoch FROM n.last_seen) AS last_seen,
               COALESCE(s.msgs, 0) AS msgs_24h, COALESCE(s.firsts, 0) AS firsts_24h,
               COALESCE(s.max_range_km, 0) AS range_24h
        FROM nodes n
        LEFT JOIN users u ON u.id = n.owner_id
        LEFT JOIN (SELECT node_id, sum(msgs) AS msgs, sum(firsts) AS firsts, max(max_range_km) AS max_range_km
                   FROM node_stats WHERE hour > now() - interval '24 hours' GROUP BY node_id) s
               ON s.node_id = n.id
        {where} ORDER BY n.name""", *args)
    now, out = time.time(), []
    for r in rows:
        d = dict(r)
        d["last_seen"] = float(d["last_seen"]) if d["last_seen"] is not None else None
        d["status"] = json.loads(d["status"]) if isinstance(d["status"], str) else d["status"]
        d["msgs_24h"], d["firsts_24h"] = int(d["msgs_24h"]), int(d["firsts_24h"])
        for (node_id, _hour), (msgs, firsts, rng) in ingestor.stats.items():
            if node_id == d["id"]:
                d["msgs_24h"] += msgs
                d["firsts_24h"] += firsts
                d["range_24h"] = max(d["range_24h"], rng)
        d["online"] = bool(d["enabled"] and d["last_seen"] is not None and now - d["last_seen"] < ONLINE_S)
        out.append(d)
    return out


async def _own_node(node_id: int, user):
    """Fetch a node the signed-in user may manage, or refuse."""
    node = await db.pool.fetchrow("SELECT id, kind, owner_id FROM nodes WHERE id = $1", node_id)
    if not node or (not user["is_admin"] and node["owner_id"] != user["id"]):
        raise HTTPException(404, "No such node")
    return node


async def _owner_for(body: NodeIn, user, current=None):
    if not user["is_admin"]:
        return user["id"] if current is None else current
    if body.owner_id is not None and not await db.pool.fetchval("SELECT 1 FROM users WHERE id = $1", body.owner_id):
        raise HTTPException(400, "That owner does not exist")
    return body.owner_id


def _node_conflict(e: Exception):
    if "nodes_udp_source_key" in str(e):
        raise HTTPException(409, "Another node already uses that source IP")
    raise e


@app.get("/api/nodes")
async def list_nodes(user=Depends(security.require_user)):
    if user["is_admin"]:
        nodes = await _node_rows()
        unknown = [{"ip": ip, "last": u[1], "datagrams": u[2]} for ip, u in udp.unknown.items()]
        owners = [dict(r) for r in await db.pool.fetch(
            "SELECT id, username, COALESCE(display_name, username) AS name FROM users ORDER BY username")]
    else:
        nodes, unknown, owners = await _node_rows("WHERE n.owner_id = $1", user["id"]), [], []
    return {"nodes": nodes, "unknown_udp": unknown, "owners": owners, "is_admin": user["is_admin"],
            "me": user["id"], "udp_port": udp_listener.bound[1] if udp_listener.bound else UDP_DEFAULT[1], "now": time.time()}


@app.get("/api/nodes/map")
async def nodes_map(user=Depends(security.require_user)):
    """Every node with a location, for the LEDs on the live map."""
    keep = ("id", "name", "kind", "lat", "lon", "online", "enabled", "last_seen", "msg_total",
            "msgs_24h", "firsts_24h", "range_24h", "owner_name")
    nodes = await _node_rows("WHERE n.lat IS NOT NULL AND n.lon IS NOT NULL")
    return {"nodes": [{k: n[k] for k in keep} for n in nodes], "now": time.time()}


@app.post("/api/nodes")
async def create_node(body: NodeIn, user=Depends(security.require_user)):
    body = _clean_node(body)
    owner = await _owner_for(body, user)
    key = security.new_node_key() if body.kind == "agent" else None
    try:
        node_id = await db.pool.fetchval(
            "INSERT INTO nodes (name, kind, key_hash, udp_source, lat, lon, enabled, owner_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING id",
            body.name, body.kind, security.sha256(key) if key else None, body.udp_source,
            body.lat, body.lon, body.enabled, owner)
    except Exception as e:
        _node_conflict(e)
    await _nodes_changed()
    return {"id": node_id, "key": key}     # the key is shown once and never stored in the clear


@app.put("/api/nodes/{node_id}")
async def update_node(node_id: int, body: NodeIn, user=Depends(security.require_user)):
    body = _clean_node(body)
    current = await _own_node(node_id, user)
    owner = await _owner_for(body, user, current["owner_id"])
    # Changing the type changes how the node connects: an RTL-SDR node needs a
    # fresh key, a dedicated receiver is matched on its source IP and has no key.
    key = None
    if current["kind"] != body.kind:
        key = security.new_node_key() if body.kind == "agent" else None
        key_sql, key_args = ", key_hash = $9", [security.sha256(key) if key else None]
    else:
        key_sql, key_args = "", []
    try:
        await db.pool.execute(
            "UPDATE nodes SET name = $2, kind = $3, udp_source = $4, lat = $5, lon = $6, enabled = $7, "
            f"owner_id = $8{key_sql} WHERE id = $1",
            node_id, body.name, body.kind, body.udp_source, body.lat, body.lon, body.enabled, owner, *key_args)
    except Exception as e:
        _node_conflict(e)
    await _nodes_changed()
    return {"ok": True, "key": key}


@app.post("/api/nodes/{node_id}/key")
async def rotate_key(node_id: int, user=Depends(security.require_user)):
    node = await _own_node(node_id, user)
    if node["kind"] != "agent":
        raise HTTPException(400, "Only RTL-SDR nodes use a key")
    key = security.new_node_key()
    await db.pool.execute("UPDATE nodes SET key_hash = $2 WHERE id = $1", node_id, security.sha256(key))
    return {"key": key}


@app.delete("/api/nodes/{node_id}")
async def delete_node(node_id: int, user=Depends(security.require_user)):
    await _own_node(node_id, user)
    await db.pool.execute("DELETE FROM nodes WHERE id = $1", node_id)
    await _nodes_changed()
    return {"ok": True}


# ---- account and public page ------------------------------------------------

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _clean_email(value: str | None) -> str | None:
    v = (value or "").strip()
    if not v:
        return None
    if len(v) > 200 or not EMAIL.match(v):
        raise HTTPException(400, "That doesn't look like an email address")
    return v


class AccountIn(BaseModel):
    email: str | None = None
    display_name: str | None = Field(default=None, max_length=80)
    public_enabled: bool = True


@app.get("/api/account")
async def get_account(user=Depends(security.require_user)):
    row = await db.pool.fetchrow(
        "SELECT username, email, display_name, public_slug, public_enabled, is_admin FROM users WHERE id = $1",
        user["id"])
    return dict(row)


@app.put("/api/account")
async def put_account(body: AccountIn, user=Depends(security.require_user)):
    await db.pool.execute(
        "UPDATE users SET email = $2, display_name = $3, public_enabled = $4 WHERE id = $1",
        user["id"], _clean_email(body.email), (body.display_name or "").strip() or None, body.public_enabled)
    return {"ok": True}


@app.get("/api/public/{slug}")
async def public_page(slug: str):
    """No sign-in. Shows an owner's receivers and packet counts, never addresses or positions."""
    owner = await db.pool.fetchrow(
        "SELECT id, COALESCE(display_name, username) AS name FROM users "
        "WHERE public_slug = $1 AND public_enabled", slug.lower())
    if not owner:
        raise HTTPException(404, "No such page")
    nodes = await _node_rows("WHERE n.owner_id = $1", owner["id"])
    network = await db.pool.fetchrow(
        "SELECT COALESCE(sum(msg_total), 0) AS total, count(*) AS nodes FROM nodes")
    return {
        "owner": owner["name"], "now": time.time(),
        "receivers": [{"name": n["name"], "kind": n["kind"], "online": n["online"], "last_seen": n["last_seen"],
                       "packets_total": n["msg_total"], "packets_24h": n["msgs_24h"],
                       "first_24h": n["firsts_24h"]} for n in nodes],
        "network": {"packets_total": int(network["total"]), "nodes": network["nodes"]},
    }


# ---- users ------------------------------------------------------------------

class UserIn(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._@-]+$")
    password: str = Field(min_length=10, max_length=256)
    is_admin: bool = False
    email: str | None = None
    display_name: str | None = Field(default=None, max_length=80)


class UserEdit(BaseModel):
    is_admin: bool
    password: str | None = Field(default=None, min_length=10, max_length=256)
    email: str | None = None
    display_name: str | None = Field(default=None, max_length=80)


class PasswordChange(BaseModel):
    current: str = Field(min_length=1, max_length=256)
    new: str = Field(min_length=10, max_length=256)


@app.get("/api/users")
async def list_users(user=Depends(security.require_admin)):
    rows = await db.pool.fetch("""
        SELECT u.id, u.username, u.is_admin, u.email, u.display_name, u.public_slug, u.public_enabled,
               extract(epoch FROM u.created_at) AS created_at, extract(epoch FROM u.last_login) AS last_login,
               (SELECT count(*) FROM nodes n WHERE n.owner_id = u.id) AS receivers
        FROM users u ORDER BY u.username""")
    return {"users": [{**dict(r), "created_at": float(r["created_at"]),
                       "last_login": float(r["last_login"]) if r["last_login"] is not None else None}
                      for r in rows],
            "me": user["id"], "now": time.time()}


@app.post("/api/users")
async def create_user(body: UserIn, user=Depends(security.require_admin)):
    name = body.username.strip().lower()
    if await db.pool.fetchval("SELECT 1 FROM users WHERE lower(username) = $1", name):
        raise HTTPException(409, "That username is already taken")
    slug = re.sub(r"[^a-z0-9]+", "-", name).strip("-") or "owner"
    if await db.pool.fetchval("SELECT 1 FROM users WHERE public_slug = $1", slug):
        slug += "-" + security.secrets.token_hex(2)
    user_id = await db.pool.fetchval(
        "INSERT INTO users (username, password_hash, is_admin, email, display_name, public_slug) "
        "VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
        name, security.hash_password(body.password), body.is_admin, _clean_email(body.email),
        (body.display_name or "").strip() or None, slug)
    return {"id": user_id}


async def _last_admin(con, user_id: int) -> bool:
    """True if user_id is the only administrator left."""
    return not await con.fetchval("SELECT 1 FROM users WHERE is_admin AND id <> $1 LIMIT 1", user_id)


@app.put("/api/users/{user_id}")
async def update_user(user_id: int, body: UserEdit, user=Depends(security.require_admin)):
    async with db.pool.acquire() as con:
        async with con.transaction():
            await con.execute("LOCK TABLE users IN EXCLUSIVE MODE")
            target = await con.fetchrow("SELECT id, is_admin FROM users WHERE id = $1", user_id)
            if not target:
                raise HTTPException(404, "No such user")
            if target["is_admin"] and not body.is_admin and await _last_admin(con, user_id):
                raise HTTPException(400, "There must be at least one administrator")
            await con.execute(
                "UPDATE users SET is_admin = $2, email = $3, display_name = $4 WHERE id = $1",
                user_id, body.is_admin, _clean_email(body.email), (body.display_name or "").strip() or None)
            if body.password:
                await con.execute("UPDATE users SET password_hash = $2 WHERE id = $1",
                                  user_id, security.hash_password(body.password))
                await con.execute("DELETE FROM sessions WHERE user_id = $1", user_id)   # signs them out everywhere
    return {"ok": True}


@app.delete("/api/users/{user_id}")
async def delete_user(user_id: int, user=Depends(security.require_admin)):
    if user_id == user["id"]:
        raise HTTPException(400, "You can't delete the account you are signed in with")
    async with db.pool.acquire() as con:
        async with con.transaction():
            await con.execute("LOCK TABLE users IN EXCLUSIVE MODE")
            if await _last_admin(con, user_id):
                raise HTTPException(400, "There must be at least one administrator")
            await con.execute("DELETE FROM users WHERE id = $1", user_id)
    return {"ok": True}


@app.post("/api/password")
async def change_password(body: PasswordChange, request: Request, user=Depends(security.require_user)):
    stored = await db.pool.fetchval("SELECT password_hash FROM users WHERE id = $1", user["id"])
    if not security.verify_password(body.current, stored):
        raise HTTPException(400, "The current password is wrong")
    token = request.cookies.get(security.SESSION_COOKIE)
    await db.pool.execute("UPDATE users SET password_hash = $2 WHERE id = $1",
                          user["id"], security.hash_password(body.new))
    # Sign out every other browser; keep this one.
    await db.pool.execute("DELETE FROM sessions WHERE user_id = $1 AND token_hash <> $2",
                          user["id"], security.sha256(token))
    return {"ok": True}


# ---- dashboard --------------------------------------------------------------

@app.get("/api/dashboard")
async def dashboard(user=Depends(security.require_user)):
    s = await db.get_settings()
    timeout = int(float(s["vessel_timeout_min"]))
    counts = await db.pool.fetchrow("""
        SELECT count(*) FILTER (WHERE kind IN ('vessel','sar') AND last_seen > now() - make_interval(mins => $1)) AS now,
               count(*) FILTER (WHERE kind IN ('vessel','sar') AND last_seen > now() - make_interval(mins => $1)
                                AND sog > 0.5) AS under_way,
               count(*) FILTER (WHERE kind IN ('vessel','sar') AND last_seen > now() - interval '24 hours') AS day,
               count(*) FILTER (WHERE kind = 'vessel' AND ais_class = 'A' AND last_seen > now() - interval '24 hours') AS class_a,
               count(*) FILTER (WHERE kind = 'vessel' AND ais_class = 'B' AND last_seen > now() - interval '24 hours') AS class_b,
               count(*) FILTER (WHERE kind = 'base' AND last_seen > now() - interval '24 hours') AS base,
               count(*) FILTER (WHERE kind = 'aton' AND last_seen > now() - interval '24 hours') AS aton,
               count(*) FILTER (WHERE kind = 'sar' AND last_seen > now() - interval '24 hours') AS sar
        FROM vessels""", timeout)
    # Unique messages per hour = messages some node was first to report.
    hours = {int(r["h"]): int(r["n"]) for r in await db.pool.fetch(
        "SELECT extract(epoch FROM hour)::bigint AS h, sum(firsts) AS n FROM node_stats "
        "WHERE hour > now() - interval '24 hours' GROUP BY hour")}
    for (_node, hour), (_msgs, firsts, _rng) in ingestor.stats.items():     # not yet flushed
        hours[hour] = hours.get(hour, 0) + firsts
    this_hour = int(time.time() // 3600) * 3600
    series = [{"t": h, "n": hours.get(h, 0)} for h in range(this_hour - 23 * 3600, this_hour + 1, 3600)]
    nodes = await db.pool.fetch(
        "SELECT id, name, kind, enabled, extract(epoch FROM last_seen) AS last_seen FROM nodes ORDER BY name")
    recent = await db.pool.fetch(
        f"SELECT {VESSEL_COLS} FROM vessels WHERE kind IN ('vessel','sar') ORDER BY last_seen DESC LIMIT 10")
    return {
        "now": time.time(), "timeout_min": timeout,
        "vessels": {k: counts[k] for k in ("now", "under_way", "day", "class_a", "class_b", "base", "aton", "sar")},
        "hourly": series,
        "nodes": [{"id": n["id"], "name": n["name"], "kind": n["kind"], "enabled": n["enabled"],
                   "last_seen": float(n["last_seen"]) if n["last_seen"] is not None else None} for n in nodes],
        "recent": [_row(r) for r in recent],
    }


# ---- listeners --------------------------------------------------------------

def _why(e: OSError) -> str:
    import errno
    return {errno.EADDRINUSE: "that port is already in use by another program",
            errno.EACCES: "this server is not allowed to use that port",
            errno.EADDRNOTAVAIL: "that address is not available on this server"}.get(
        e.errno, "that port is already in use by another program, or this server may not use it")


def host_addresses() -> list[dict]:
    """Addresses this machine has, for the Listeners drop-downs."""
    out = [{"ip": "0.0.0.0", "label": "All addresses"}]
    try:
        import psutil
        for name, addrs in sorted(psutil.net_if_addrs().items()):
            for a in addrs:
                if a.family == socket.AF_INET:
                    out.append({"ip": a.address, "label": f"{a.address} ({name})"})
    except Exception:
        log.exception("Could not list network addresses")
    return out


def web_listening() -> tuple[str, int]:
    host, _, port = os.environ.get("AIS_WEB_LISTEN", "0.0.0.0|8000").partition("|")
    return host, int(port)


class ListenersIn(BaseModel):
    web_host: str
    web_port: int = Field(ge=1, le=65535)
    udp_host: str
    udp_port: int = Field(ge=1, le=65535)


def _listen_ip(value: str, what: str) -> str:
    try:
        ip = str(ipaddress.ip_address(value.strip()))
    except ValueError:
        raise HTTPException(400, f"{what}: that is not an IP address")
    if ip not in {a["ip"] for a in host_addresses()}:
        raise HTTPException(400, f"{what}: {ip} is not an address on this server")
    return ip


@app.get("/api/listeners")
async def get_listeners(user=Depends(security.require_admin)):
    s = await db.get_settings()
    web = web_listening()
    return {
        "web_host": s["web_host"], "web_port": int(s["web_port"]),
        "udp_host": s["udp_host"], "udp_port": int(s["udp_port"]),
        "addresses": host_addresses(),
        "web_now": {"host": web[0], "port": web[1]},
        "udp_now": {"host": udp_listener.bound[0], "port": udp_listener.bound[1]} if udp_listener.bound else None,
        "web_fallback": os.environ.get("AIS_WEB_FALLBACK", ""),
        "udp_error": udp_listener.error,
        "managed": "AIS_WEB_LISTEN" in os.environ,     # started through app.run, so a restart applies changes
    }


@app.put("/api/listeners")
async def put_listeners(body: ListenersIn, user=Depends(security.require_admin)):
    web_host, udp_host = _listen_ip(body.web_host, "Web address"), _listen_ip(body.udp_host, "UDP address")
    # UDP moves straight away; if the new address can't be opened the old one stays.
    try:
        await udp_listener.bind(udp_host, body.udp_port)
    except OSError as e:
        raise HTTPException(400, f"Can't listen for UDP on {udp_host} port {body.udp_port}: {_why(e)}")
    await db.put_settings({"udp_host": udp_host, "udp_port": str(body.udp_port)})

    web_changed = (web_host, body.web_port) != web_listening()
    if web_changed:
        if body.web_port != web_listening()[1]:        # a different port can be tested before committing to it
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind((web_host, body.web_port))
            except OSError as e:
                raise HTTPException(400, f"Can't use web port {body.web_port} on {web_host}: {_why(e)}")
        if "AIS_WEB_LISTEN" in os.environ:
            # Stop cleanly a moment after replying; Docker (or systemd) starts us again on the new address.
            asyncio.get_running_loop().call_later(1.0, os.kill, os.getpid(), signal.SIGTERM)
    await db.put_settings({"web_host": web_host, "web_port": str(body.web_port)})
    if not web_changed:
        os.environ.pop("AIS_WEB_FALLBACK", None)       # saved setting now matches what is in use
    return {"ok": True, "web_changed": web_changed,
            "restarting": web_changed and "AIS_WEB_LISTEN" in os.environ}


# ---- settings ---------------------------------------------------------------

_SUBDOMAINS = re.compile(r"\{([a-z])-([a-z])\}")


def clean_tile_url(value: str) -> str:
    """Check a pasted XYZ tile address. Blank is allowed (layer not offered)."""
    v = (value or "").strip()
    if not v:
        return ""
    # LINZ also hands out the WMTS spelling of the same address.
    v = v.replace("{TileMatrix}", "{z}").replace("{TileCol}", "{x}").replace("{TileRow}", "{y}")
    if len(v) > 600 or not v.startswith("https://") or re.search(r"[\s\"'<>]", v):
        raise HTTPException(400, "A tile address must be a single https:// address")
    if not all(tok in v for tok in ("{z}", "{x}", "{y}")):
        raise HTTPException(400, "A tile address must contain {z}, {x} and {y}")
    return v


def tile_urls(v: str) -> list[str]:
    """Expand a 'tiles-{a-d}.example' style address into one address per subdomain."""
    m = _SUBDOMAINS.search(v)
    if not m:
        return [v]
    return [v[:m.start()] + chr(c) + v[m.end():] for c in range(ord(m.group(1)), ord(m.group(2)) + 1)][:8]


class SettingsIn(BaseModel):
    retention_days: int = Field(ge=1, le=3650)
    position_interval_s: int = Field(ge=0, le=3600)
    vessel_timeout_min: int = Field(ge=1, le=10080)
    map_lat: float = Field(ge=-90, le=90)
    map_lon: float = Field(ge=-180, le=180)
    map_zoom: float = Field(ge=1, le=18)
    map_chart_url: str = Field(default="", max_length=600)
    map_aerial_url: str = Field(default="", max_length=600)
    map_default_layer: str = Field(default="osm", pattern="^(osm|charts|aerial)$")


@app.get("/api/settings")
async def get_settings(user=Depends(security.require_admin)):
    return await db.get_settings()


@app.put("/api/settings")
async def put_settings(body: SettingsIn, user=Depends(security.require_admin)):
    body.map_chart_url = clean_tile_url(body.map_chart_url)
    body.map_aerial_url = clean_tile_url(body.map_aerial_url)
    await db.put_settings({k: str(v) for k, v in body.model_dump().items()})
    await ingestor.reload()
    return {"ok": True}


# ---- live updates -----------------------------------------------------------

@app.websocket("/ws")
async def live(ws: WebSocket):
    if not await security.ws_user(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    q: asyncio.Queue = asyncio.Queue(maxsize=2000)
    hub.clients.add(q)

    async def reader():            # notices the browser going away
        try:
            while True:
                await ws.receive_text()
        except Exception:
            pass

    r = asyncio.create_task(reader())
    try:
        while q in hub.clients and not r.done():
            try:
                first = await asyncio.wait_for(q.get(), timeout=20)
            except asyncio.TimeoutError:
                await ws.send_text('{"type":"ping"}')
                continue
            batch = [first]
            while not q.empty() and len(batch) < 200:
                batch.append(q.get_nowait())
            await ws.send_text("[" + ",".join(batch) + "]")
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.clients.discard(q)
        r.cancel()
        try:
            await ws.close()
        except Exception:
            pass
