"""AIS platform: node ingest, live map and admin API."""
import asyncio
import ipaddress
import json
import logging
import pathlib
import re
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
UDP_PORT = 10110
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


hub = Hub()
ingestor = Ingestor(hub)
udp = UdpFeed(ingestor)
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
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(lambda: udp, local_addr=("0.0.0.0", UDP_PORT))
    tasks = [
        asyncio.create_task(udp.flush_forever()),
        asyncio.create_task(_every(60, ingestor.housekeeping, "housekeeping")),
        asyncio.create_task(_every(30, udp.reload, "udp reload")),
        asyncio.create_task(_every(3600, ingestor.purge, "purge")),
    ]
    log.info("AIS platform up; UDP NMEA on port %s", UDP_PORT)
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        transport.close()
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
                    ("/users", "users.html"), ("/account", "account.html")):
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
                "INSERT INTO users (username, password_hash) VALUES ($1, $2) RETURNING id",
                body.username.strip().lower(), security.hash_password(body.password))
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

class NodeIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: str = Field(default="agent", pattern="^(agent|udp)$")
    udp_source: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    enabled: bool = True


def _clean_node(body: NodeIn) -> NodeIn:
    body.name = body.name.strip()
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


@app.get("/api/nodes")
async def list_nodes(user=Depends(security.require_admin)):
    rows = await db.pool.fetch("""
        SELECT n.id, n.name, n.kind, n.udp_source, n.enabled, n.lat, n.lon, n.last_ip, n.msg_total, n.status,
               extract(epoch FROM n.last_seen) AS last_seen,
               COALESCE(s.msgs, 0) AS msgs_24h, COALESCE(s.firsts, 0) AS firsts_24h,
               COALESCE(s.max_range_km, 0) AS range_24h
        FROM nodes n
        LEFT JOIN (SELECT node_id, sum(msgs) AS msgs, sum(firsts) AS firsts, max(max_range_km) AS max_range_km
                   FROM node_stats WHERE hour > now() - interval '24 hours' GROUP BY node_id) s
               ON s.node_id = n.id
        ORDER BY n.name""")
    out = []
    for r in rows:
        d = dict(r)
        d["last_seen"] = float(d["last_seen"]) if d["last_seen"] is not None else None
        d["status"] = json.loads(d["status"]) if isinstance(d["status"], str) else d["status"]
        d["msgs_24h"], d["firsts_24h"] = int(d["msgs_24h"]), int(d["firsts_24h"])
        # Add what has been counted since the last one-minute flush.
        for (node_id, _hour), (msgs, firsts, rng) in ingestor.stats.items():
            if node_id == d["id"]:
                d["msgs_24h"] += msgs
                d["firsts_24h"] += firsts
                d["range_24h"] = max(d["range_24h"], rng)
        out.append(d)
    unknown = [{"ip": ip, "last": u[1], "datagrams": u[2]} for ip, u in udp.unknown.items()]
    return {"nodes": out, "unknown_udp": unknown, "udp_port": UDP_PORT, "now": time.time()}


@app.post("/api/nodes")
async def create_node(body: NodeIn, user=Depends(security.require_admin)):
    body = _clean_node(body)
    key = security.new_node_key() if body.kind == "agent" else None
    try:
        node_id = await db.pool.fetchval(
            "INSERT INTO nodes (name, kind, key_hash, udp_source, lat, lon, enabled) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id",
            body.name, body.kind, security.sha256(key) if key else None, body.udp_source,
            body.lat, body.lon, body.enabled)
    except Exception as e:
        if "nodes_udp_source_key" in str(e):
            raise HTTPException(409, "Another node already uses that source IP")
        raise
    await _nodes_changed()
    return {"id": node_id, "key": key}     # the key is shown once and never stored in the clear


@app.put("/api/nodes/{node_id}")
async def update_node(node_id: int, body: NodeIn, user=Depends(security.require_admin)):
    body = _clean_node(body)
    current = await db.pool.fetchrow("SELECT kind FROM nodes WHERE id = $1", node_id)
    if not current:
        raise HTTPException(404, "No such node")
    if current["kind"] != body.kind:
        raise HTTPException(400, "A node's type can't be changed; delete it and add a new one")
    try:
        await db.pool.execute(
            "UPDATE nodes SET name = $2, udp_source = $3, lat = $4, lon = $5, enabled = $6 WHERE id = $1",
            node_id, body.name, body.udp_source, body.lat, body.lon, body.enabled)
    except Exception as e:
        if "nodes_udp_source_key" in str(e):
            raise HTTPException(409, "Another node already uses that source IP")
        raise
    await _nodes_changed()
    return {"ok": True}


@app.post("/api/nodes/{node_id}/key")
async def rotate_key(node_id: int, user=Depends(security.require_admin)):
    key = security.new_node_key()
    done = await db.pool.execute(
        "UPDATE nodes SET key_hash = $2 WHERE id = $1 AND kind = 'agent'", node_id, security.sha256(key))
    if done.endswith(" 0"):
        raise HTTPException(404, "No such agent node")
    return {"key": key}


@app.delete("/api/nodes/{node_id}")
async def delete_node(node_id: int, user=Depends(security.require_admin)):
    await db.pool.execute("DELETE FROM nodes WHERE id = $1", node_id)
    await _nodes_changed()
    return {"ok": True}


# ---- users ------------------------------------------------------------------

class UserIn(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9._@-]+$")
    password: str = Field(min_length=10, max_length=256)
    is_admin: bool = False


class UserEdit(BaseModel):
    is_admin: bool
    password: str | None = Field(default=None, min_length=10, max_length=256)


class PasswordChange(BaseModel):
    current: str = Field(min_length=1, max_length=256)
    new: str = Field(min_length=10, max_length=256)


@app.get("/api/users")
async def list_users(user=Depends(security.require_admin)):
    rows = await db.pool.fetch("""
        SELECT u.id, u.username, u.is_admin, extract(epoch FROM u.created_at) AS created_at,
               extract(epoch FROM u.last_login) AS last_login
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
    user_id = await db.pool.fetchval(
        "INSERT INTO users (username, password_hash, is_admin) VALUES ($1, $2, $3) RETURNING id",
        name, security.hash_password(body.password), body.is_admin)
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
            await con.execute("UPDATE users SET is_admin = $2 WHERE id = $1", user_id, body.is_admin)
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
