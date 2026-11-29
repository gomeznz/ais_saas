"""Turns raw AIS NMEA sentences from any node into vessel and position rows.

Reception is pooled: every node's messages go into one store. The same radio
message heard by two nodes is decoded and stored once, but each node is still
credited for hearing it (see node_stats).
"""
import json
import logging
import math
import re
import time
from datetime import datetime, timezone

from pyais import decode as ais_decode

from . import db

log = logging.getLogger("ais.ingest")

DEDUPE_WINDOW_S = 30      # identical payload inside this window = same transmission
PARTIAL_TIMEOUT_S = 15    # give up waiting for the rest of a multi-part message
_SENTENCE = re.compile(r"^![A-Z]{2}VDM,")


def parse_sentence(line: str):
    """Return (total, num, seq, channel, payload, clean_sentence) or None."""
    line = line.strip()
    if line.startswith("\\"):                 # NMEA 4 tag block: \s:station,c:123*hh\!AIVDM...
        end = line.find("\\", 1)
        if end < 0:
            return None
        line = line[end + 1:]
    start = line.find("!")
    if start < 0:
        return None
    line = line[start:]
    if not _SENTENCE.match(line):
        return None
    body, star, checksum = line.partition("*")
    if star:
        calc = 0
        for ch in body[1:]:
            calc ^= ord(ch)
        try:
            if calc != int(checksum[:2], 16):
                return None
        except ValueError:
            return None
        line = body + "*" + checksum[:2]
    parts = body.split(",")
    if len(parts) < 7:
        return None
    try:
        total, num = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if not (1 <= num <= total <= 9) or not parts[5]:
        return None
    return total, num, parts[3], parts[4], parts[5], line


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def _text(v):
    if v is None:
        return None
    v = str(v).replace("@", " ").strip()
    return v or None


def _num(v, bad):
    if v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if v >= bad else v


def _position(m):
    lat, lon = m.get("lat"), m.get("lon")
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
        return None
    if lat == 0 and lon == 0:
        return None
    return float(lat), float(lon)


def summarise(m: dict) -> dict | None:
    """Reduce a decoded AIS message to the fields we keep. None = not interesting."""
    t = m.get("msg_type")
    mmsi = m.get("mmsi")
    if not mmsi:
        return None
    out = {"mmsi": int(mmsi)}
    if t in (1, 2, 3, 18, 19, 27, 9):
        pos = _position(m)
        if not pos:
            return None
        heading = m.get("heading")
        status = m.get("status")
        out.update(
            pos=pos,
            kind="sar" if t == 9 else "vessel",
            ais_class=None if t == 9 else ("B" if t in (18, 19) else "A"),
            sog=_num(m.get("speed"), 102.3 if t != 9 else 1023),
            cog=_num(m.get("course"), 360),
            heading=None if heading is None or int(heading) >= 360 else int(heading),
            nav_status=None if status is None else int(status),
        )
        if t == 19:
            out["static"] = _static(m)
        return out
    if t in (4, 11):
        pos = _position(m)
        if not pos:
            return None
        out.update(pos=pos, kind="base", ais_class=None, sog=None, cog=None, heading=None, nav_status=None)
        return out
    if t == 21:
        pos = _position(m)
        if not pos:
            return None
        out.update(pos=pos, kind="aton", ais_class=None, sog=None, cog=None, heading=None,
                   nav_status=None, static={"name": _text(m.get("name"))})
        return out
    if t == 5:
        out.update(ais_class="A", static=_static(m))
        return out
    if t == 24:
        out.update(ais_class="B", static=_static(m))
        return out
    return None


def _static(m: dict) -> dict:
    def dim(k):
        v = m.get(k)
        return int(v) if v else None

    ship_type = m.get("ship_type")
    imo = m.get("imo")
    draught = m.get("draught")
    return {
        "name": _text(m.get("shipname")),
        "callsign": _text(m.get("callsign")),
        "imo": int(imo) if imo else None,
        "ship_type": int(ship_type) if ship_type else None,
        "to_bow": dim("to_bow"), "to_stern": dim("to_stern"),
        "to_port": dim("to_port"), "to_starboard": dim("to_starboard"),
        "draught": float(draught) if draught else None,
        "destination": _text(m.get("destination")),
    }


POSITION_SQL = """
INSERT INTO vessels (mmsi, kind, ais_class, lat, lon, sog, cog, heading, nav_status,
                     pos_time, first_seen, last_seen, last_node_id)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $10, $10, $11)
ON CONFLICT (mmsi) DO UPDATE SET
    kind = EXCLUDED.kind,
    ais_class = COALESCE(EXCLUDED.ais_class, vessels.ais_class),
    lat = EXCLUDED.lat, lon = EXCLUDED.lon, sog = EXCLUDED.sog, cog = EXCLUDED.cog,
    heading = EXCLUDED.heading, nav_status = EXCLUDED.nav_status,
    pos_time = EXCLUDED.pos_time,
    last_seen = GREATEST(vessels.last_seen, EXCLUDED.last_seen),
    last_node_id = EXCLUDED.last_node_id
WHERE vessels.pos_time IS NULL OR vessels.pos_time <= EXCLUDED.pos_time
"""

STATIC_SQL = """
INSERT INTO vessels (mmsi, ais_class, name, callsign, imo, ship_type, to_bow, to_stern,
                     to_port, to_starboard, draught, destination, first_seen, last_seen, last_node_id)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $13, $14)
ON CONFLICT (mmsi) DO UPDATE SET
    ais_class = COALESCE(EXCLUDED.ais_class, vessels.ais_class),
    name = COALESCE(EXCLUDED.name, vessels.name),
    callsign = COALESCE(EXCLUDED.callsign, vessels.callsign),
    imo = COALESCE(EXCLUDED.imo, vessels.imo),
    ship_type = COALESCE(EXCLUDED.ship_type, vessels.ship_type),
    to_bow = COALESCE(EXCLUDED.to_bow, vessels.to_bow),
    to_stern = COALESCE(EXCLUDED.to_stern, vessels.to_stern),
    to_port = COALESCE(EXCLUDED.to_port, vessels.to_port),
    to_starboard = COALESCE(EXCLUDED.to_starboard, vessels.to_starboard),
    draught = COALESCE(EXCLUDED.draught, vessels.draught),
    destination = COALESCE(EXCLUDED.destination, vessels.destination),
    last_seen = GREATEST(vessels.last_seen, EXCLUDED.last_seen)
"""

HISTORY_SQL = """
INSERT INTO positions (mmsi, ts, lat, lon, sog, cog, heading, nav_status, node_id)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
"""


class Ingestor:
    def __init__(self, hub):
        self.hub = hub
        self.partials: dict = {}      # (node, channel, seq) -> [started, total, {num: (payload, sentence)}]
        self.seen: dict = {}          # payload -> (monotonic time, position or None)
        self.last_pos: dict = {}      # mmsi -> newest position time seen (epoch)
        self.last_stored: dict = {}   # mmsi -> time of last stored track point (epoch)
        self.stats: dict = {}         # (node, hour epoch) -> [msgs, firsts, max_range_km]
        self.node_pos: dict = {}      # node -> (lat, lon), for range statistics
        self.position_interval = 30.0

    async def reload(self) -> None:
        s = await db.get_settings()
        self.position_interval = float(s["position_interval_s"])
        rows = await db.pool.fetch("SELECT id, lat, lon FROM nodes WHERE lat IS NOT NULL AND lon IS NOT NULL")
        self.node_pos = {r["id"]: (r["lat"], r["lon"]) for r in rows}

    # ---- sentence handling -------------------------------------------------

    def _assemble(self, node_id: int, line: str):
        """Feed one sentence; return (payload_key, [sentences]) when a message is complete."""
        parsed = parse_sentence(line)
        if not parsed:
            return None
        total, num, seq, channel, payload, sentence = parsed
        if total == 1:
            return payload, [sentence]
        key = (node_id, channel, seq)
        now = time.monotonic()
        entry = self.partials.get(key)
        if num == 1 or entry is None or entry[1] != total or now - entry[0] > PARTIAL_TIMEOUT_S:
            if num != 1:
                return None
            entry = [now, total, {}]
            self.partials[key] = entry
        entry[2][num] = (payload, sentence)
        if len(entry[2]) < total:
            return None
        del self.partials[key]
        parts = [entry[2][i] for i in range(1, total + 1)]
        return "".join(p[0] for p in parts), [p[1] for p in parts]

    def _credit(self, node_id: int, ts: float, first: bool, pos) -> None:
        hour = int(ts // 3600) * 3600
        s = self.stats.setdefault((node_id, hour), [0, 0, 0.0])
        s[0] += 1
        if first:
            s[1] += 1
        here = self.node_pos.get(node_id)
        if pos and here:
            rng = haversine_km(here[0], here[1], pos[0], pos[1])
            if rng < 1000:          # anything further is a bad position, not good propagation
                s[2] = max(s[2], rng)

    async def process(self, node_id: int, items, remote_ip: str | None = None, status: dict | None = None) -> int:
        """items: iterable of (epoch_seconds or None, sentence). Returns sentences accepted."""
        now_wall = time.time()
        accepted = complete = 0       # sentences taken in, whole messages (packets) they made
        ops, updates = [], {}
        for ts, line in items:
            done = self._assemble(node_id, line)
            if parse_sentence(line):
                accepted += 1
            if not done:
                continue
            complete += 1
            payload_key, sentences = done
            try:
                ts = float(ts) if ts is not None else now_wall
            except (TypeError, ValueError):
                ts = now_wall
            if ts > now_wall + 60 or ts < now_wall - 48 * 3600:
                ts = now_wall
            mono = time.monotonic()
            prev = self.seen.get(payload_key)
            if prev and mono - prev[0] < DEDUPE_WINDOW_S:
                self._credit(node_id, ts, False, prev[1])
                continue
            try:
                msg = ais_decode(*[s.encode("ascii", "ignore") for s in sentences]).asdict()
            except Exception:
                self.seen[payload_key] = (mono, None)
                self._credit(node_id, ts, True, None)
                continue
            info = summarise(msg)
            pos = info.get("pos") if info else None
            self.seen[payload_key] = (mono, pos)
            self._credit(node_id, ts, True, pos)
            if info:
                self._plan(info, ts, node_id, ops, updates)

        async with db.pool.acquire() as con:
            async with con.transaction():
                for sql, args in ops:
                    await con.execute(sql, *args)
                await con.execute(
                    "UPDATE nodes SET last_seen = now(), last_ip = COALESCE($2, last_ip), "
                    "msg_total = msg_total + $3, status = COALESCE($4::jsonb, status) WHERE id = $1",
                    node_id, remote_ip, complete, json.dumps(status) if status is not None else None,
                )
        for u in updates.values():
            self.hub.broadcast({"type": "vessel", "vessel": u})
        if complete:            # lets the live map blink this node's LED
            self.hub.broadcast({"type": "node", "id": node_id, "n": complete})
        return accepted

    def _plan(self, info: dict, ts: float, node_id: int, ops: list, updates: dict) -> None:
        mmsi = info["mmsi"]
        when = datetime.fromtimestamp(ts, timezone.utc)
        upd = updates.setdefault(mmsi, {"mmsi": mmsi})
        upd["last_seen"] = max(upd.get("last_seen", 0), ts)
        static = info.get("static")
        if static:
            ops.append((STATIC_SQL, (
                mmsi, info.get("ais_class"), static.get("name"), static.get("callsign"),
                static.get("imo"), static.get("ship_type"), static.get("to_bow"),
                static.get("to_stern"), static.get("to_port"), static.get("to_starboard"),
                static.get("draught"), static.get("destination"), when, node_id,
            )))
            upd.update({k: v for k, v in static.items() if v is not None})
            if info.get("ais_class"):
                upd["ais_class"] = info["ais_class"]
        pos = info.get("pos")
        if not pos:
            return
        lat, lon = pos
        row = (info["sog"], info["cog"], info["heading"], info["nav_status"])
        ops.append((POSITION_SQL, (mmsi, info["kind"], info["ais_class"], lat, lon, *row, when, node_id)))
        if ts >= self.last_pos.get(mmsi, 0):
            self.last_pos[mmsi] = ts
            upd.update(kind=info["kind"], lat=lat, lon=lon, sog=info["sog"], cog=info["cog"],
                       heading=info["heading"], nav_status=info["nav_status"], pos_time=ts, node_id=node_id)
            if info["ais_class"]:
                upd["ais_class"] = info["ais_class"]
        if info["kind"] in ("vessel", "sar") and abs(ts - self.last_stored.get(mmsi, 0)) >= self.position_interval:
            self.last_stored[mmsi] = ts
            ops.append((HISTORY_SQL, (mmsi, when, lat, lon, *row, node_id)))

    # ---- periodic work -----------------------------------------------------

    async def housekeeping(self) -> None:
        """Run about once a minute."""
        mono, wall = time.monotonic(), time.time()
        self.seen = {k: v for k, v in self.seen.items() if mono - v[0] < DEDUPE_WINDOW_S * 2}
        self.partials = {k: v for k, v in self.partials.items() if mono - v[0] < PARTIAL_TIMEOUT_S}
        self.last_pos = {k: v for k, v in self.last_pos.items() if wall - v < 86400}
        self.last_stored = {k: v for k, v in self.last_stored.items() if wall - v < 86400}
        stats, self.stats = self.stats, {}
        if stats:
            async with db.pool.acquire() as con:
                async with con.transaction():
                    for (node_id, hour), (msgs, firsts, rng) in stats.items():
                        await con.execute(
                            "INSERT INTO node_stats (node_id, hour, msgs, firsts, max_range_km) "
                            "SELECT $1, $2, $3, $4, $5 WHERE EXISTS (SELECT 1 FROM nodes WHERE id = $1) "
                            "ON CONFLICT (node_id, hour) DO UPDATE SET "
                            "msgs = node_stats.msgs + EXCLUDED.msgs, "
                            "firsts = node_stats.firsts + EXCLUDED.firsts, "
                            "max_range_km = GREATEST(node_stats.max_range_km, EXCLUDED.max_range_km)",
                            node_id, datetime.fromtimestamp(hour, timezone.utc), msgs, firsts, rng,
                        )
        await self.reload()

    async def purge(self) -> None:
        """Run about once an hour: drop history older than the retention setting."""
        days = int(float((await db.get_settings())["retention_days"]))
        await db.pool.execute("DELETE FROM positions WHERE ts < now() - make_interval(days => $1)", days)
        await db.pool.execute("DELETE FROM node_stats WHERE hour < now() - make_interval(days => $1)", max(days, 30))
        await db.pool.execute("DELETE FROM sessions WHERE expires_at < now()")
