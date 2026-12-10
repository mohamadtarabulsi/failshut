"""``make demo``: four scenarios against real Postgres and Redis (``--logs`` adds the alert lines).

Each scenario runs inside one transaction that is rolled back afterwards, under a Redis
key prefix that is deleted afterwards, so the demo leaves nothing behind and can be
rerun. Each scenario also checks what it prints: exit code 1 means a claim failed.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import uuid
from collections.abc import Awaitable, Callable

import asyncpg
from redis.exceptions import RedisError

from demo.scenarios import DemoContext, DemoFailure, kill_switch, naked_short, outage, spend_cap
from failclosed.core.clock import ManualClock
from failclosed.core.db import DB_ERRORS, SingleConnectionSource, apply_migrations
from failclosed.core.logging import configure_logging
from failclosed.core.redis_client import make_redis
from failclosed.core.settings import Settings

_UNREACHABLE: tuple[type[Exception], ...] = (*DB_ERRORS, RedisError)
Scenario = tuple[str, Callable[[DemoContext], Awaitable[None]]]
SCENARIOS: tuple[Scenario, ...] = (
    (outage.TITLE, outage.run),
    (spend_cap.TITLE, spend_cap.run),
    (kill_switch.TITLE, kill_switch.run),
    (naked_short.TITLE, naked_short.run),
)


async def run_all(settings: Settings) -> None:
    """Apply migrations, then run each scenario in its own rolled-back transaction.

    Args:
        settings: Process settings (database and Redis URLs).
    """
    settings.require("database_url", "redis_url")
    conn = await asyncpg.connect(settings.database_url, timeout=settings.db_connect_timeout_s)
    redis = make_redis(
        settings.redis_url,
        socket_timeout_s=settings.redis_socket_timeout_s,
        connect_timeout_s=settings.redis_connect_timeout_s,
    )
    run_prefix = f"failclosed-demo:{uuid.uuid4().hex[:8]}"
    try:
        await apply_migrations(conn, timeout_s=30, app_role=settings.db_app_role)
        for number, (title, scenario) in enumerate(SCENARIOS, start=1):
            print(f"\n=== {number}. {title}")
            transaction = conn.transaction()
            await transaction.start()
            try:
                context = DemoContext(
                    SingleConnectionSource(conn),
                    redis,
                    f"{run_prefix}:{number}",
                    ManualClock(),
                    print,
                    app_role=settings.db_app_role,
                )
                await scenario(context)
            finally:
                await transaction.rollback()
    finally:
        keys = [key async for key in redis.scan_iter(match=f"{run_prefix}:*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()
        await conn.close()


def main() -> int:
    """Entry point.

    Returns:
        0 when every scenario held, 1 when one did not, 2 when infrastructure is missing.
    """
    # Alerts the rails raise (spend flag engaged, kill switch engaged) are shown with --logs.
    show_logs = "--logs" in sys.argv[1:]
    configure_logging(json=False, level=logging.WARNING, silent=not show_logs)
    try:
        asyncio.run(run_all(Settings.from_env()))
    except DemoFailure as exc:
        print(f"\nDEMO FAILED: {exc}", file=sys.stderr)
        return 1
    except _UNREACHABLE as exc:
        print(f"\nPostgres or Redis unreachable ({type(exc).__name__}): run `make up` first", file=sys.stderr)
        return 2
    print("\nAll four scenarios held.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
