"""Database pool, migrations and the settings table."""
import os
import pathlib

import asyncpg

MIGRATIONS = pathlib.Path(__file__).parent / "migrations"

# Every setting is edited from the Settings web page; these are the defaults.
DEFAULT_SETTINGS = {
    "retention_days": "30",        # how long position history is kept
    "position_interval_s": "30",   # minimum gap between stored track points per vessel
    "vessel_timeout_min": "60",    # vessels not heard for this long drop off the live map
    "map_lat": "-46.6",
    "map_lon": "168.3",
    "map_zoom": "8",
    "map_chart_url": "",           # XYZ tile address for nautical chart images (e.g. LINZ Data Service)
    "map_aerial_url": "",          # XYZ tile address for aerial imagery (e.g. LINZ Basemaps)
    "map_default_layer": "osm",    # osm | charts | aerial
    # Listeners (Settings page, Listeners section). 0.0.0.0 = every address on this machine.
    "web_host": "0.0.0.0",
    "web_port": "8000",
    "udp_host": "0.0.0.0",
    "udp_port": "10110",           # 10110 is the registered port for NMEA 0183 over IP
}

pool: asyncpg.Pool | None = None


async def connect() -> asyncpg.Pool:
    global pool
    url = os.environ.get("DATABASE_URL", "postgresql://ais:ais@localhost:5432/ais")
    pool = await asyncpg.create_pool(url, min_size=1, max_size=10)
    await migrate()
    return pool


async def close() -> None:
    if pool:
        await pool.close()


async def migrate() -> None:
    async with pool.acquire() as con:
        await con.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        # One instance at a time may run migrations.
        await con.execute("SELECT pg_advisory_lock(7411001)")
        try:
            done = {r["name"] for r in await con.fetch("SELECT name FROM schema_migrations")}
            for path in sorted(MIGRATIONS.glob("*.sql")):
                if path.name in done:
                    continue
                async with con.transaction():
                    await con.execute(path.read_text())
                    await con.execute("INSERT INTO schema_migrations (name) VALUES ($1)", path.name)
        finally:
            await con.execute("SELECT pg_advisory_unlock(7411001)")


async def get_settings() -> dict[str, str]:
    rows = await pool.fetch("SELECT key, value FROM settings")
    out = dict(DEFAULT_SETTINGS)
    out.update({r["key"]: r["value"] for r in rows if r["key"] in DEFAULT_SETTINGS})
    return out


async def put_settings(values: dict[str, str]) -> None:
    async with pool.acquire() as con:
        async with con.transaction():
            for k, v in values.items():
                if k in DEFAULT_SETTINGS:
                    await con.execute(
                        "INSERT INTO settings (key, value) VALUES ($1, $2) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                        k, str(v),
                    )
