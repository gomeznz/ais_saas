"""Starts the web server on the address and port chosen on the Settings page.

Run with:  python -m app.run
If the saved address can't be used (for example the IP is no longer on this
machine), the server falls back to all addresses on port 8000 so the Settings
page stays reachable, and says so there.
"""
import asyncio
import logging
import os
import socket

import asyncpg
import uvicorn

from .db import DEFAULT_SETTINGS

log = logging.getLogger("ais.run")
FALLBACK = ("0.0.0.0", 8000)


async def saved_listener() -> tuple[str, int]:
    url = os.environ.get("DATABASE_URL", "postgresql://ais:ais@localhost:5432/ais")
    host, port = DEFAULT_SETTINGS["web_host"], DEFAULT_SETTINGS["web_port"]
    for attempt in range(30):                      # the database may still be starting
        try:
            con = await asyncpg.connect(url)
            break
        except (OSError, asyncpg.PostgresError):
            await asyncio.sleep(2)
    else:
        return FALLBACK
    try:
        if await con.fetchval("SELECT to_regclass('settings')"):
            rows = await con.fetch("SELECT key, value FROM settings WHERE key IN ('web_host', 'web_port')")
            saved = {r["key"]: r["value"] for r in rows}
            host, port = saved.get("web_host", host), saved.get("web_port", port)
    finally:
        await con.close()
    return host, int(port)


def can_bind(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
        return True
    except OSError as e:
        log.error("Cannot listen on %s port %s: %s", host, port, e)
        return False


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host, port = asyncio.run(saved_listener())
    if not can_bind(host, port):
        os.environ["AIS_WEB_FALLBACK"] = f"{host} port {port}"
        host, port = FALLBACK
    os.environ["AIS_WEB_LISTEN"] = f"{host}|{port}"
    log.info("Web and node ingest listening on %s port %s", host, port)
    uvicorn.run("app.main:app", host=host, port=port, proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
