#!/usr/bin/env python3
"""Run only Flight init_db in a network-none candidate, on a disposable schema-only PG socket.

Not a live migration. No app startup, polling, worker, web server or provider calls.
"""
import asyncio
import os
from pathlib import Path
import socket
import stat

SOCKET_DIR = Path("/run/flight-schema-rehearsal")
DB_NAME = "flight_schema_rehearsal"
DB_USER = "flight_schema_rehearsal"
FAKE_TOKEN = "123456:synthetic_rehearsal_only"

class Refused(ValueError):
    pass


def check_isolation(env, interfaces, socket_is_socket):
    if env.get("FLIGHT_SCHEMA_REHEARSAL") != "1" or env.get("BOT_TOKEN") != FAKE_TOKEN:
        raise Refused("explicit synthetic rehearsal flag/token required")
    if set(interfaces) != {"lo"} or not socket_is_socket:
        raise Refused("network-none and exact disposable Unix socket required")
    for key in ("TRAVELPAYOUTS_TOKEN", "AFFILIATE_MARKER", "TELEGRAM_PROXY_URL",
                "TELEGRAM_BOT_TOKEN", "AIRLABS_API_KEY", "DATABASE_URL", "DB_PASSWORD"):
        if env.get(key):
            raise Refused("production/provider configuration forbidden")


async def rehearse():
    # Do not import bot.main or bot.passenger_web; both include active services.
    from bot import config
    config.DATABASE_URL = (
        "postgresql+asyncpg://" + DB_USER + "@/" + DB_NAME + "?host=" + str(SOCKET_DIR)
    )
    from database.database import engine, init_db
    from sqlalchemy import text
    try:
        async with engine.connect() as conn:
            row = (await conn.execute(text(
                "SELECT current_database(), current_user, inet_server_addr() IS NULL"
            ))).one()
            if tuple(row) != (DB_NAME, DB_USER, True):
                raise Refused("not the exact disposable schema rehearsal database/socket")
        await init_db()
    finally:
        await engine.dispose()


def main():
    try:
        p = SOCKET_DIR / ".s.PGSQL.5432"
        safe = p.exists() and not p.is_symlink() and stat.S_ISSOCK(p.stat().st_mode)
        check_isolation(os.environ, [x[1] for x in socket.if_nameindex()], safe)
        asyncio.run(rehearse())
        print("FLIGHT_ISOLATED_INIT_DB_ONLY_PASS")
    except Exception:
        raise SystemExit("FLIGHT_SCHEMA_REHEARSAL_REFUSED") from None


if __name__ == "__main__":
    main()
