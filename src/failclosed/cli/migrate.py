"""Apply failclosed's SQL migrations in order.

``failclosed-migrate`` applies the migrations shipped inside the package to the
database in ``FAILCLOSED_DATABASE_URL``. ``--dir`` points at another folder of
``NNNN_name.sql`` files. ``--print-sql`` prints the SQL instead of applying it, for
projects that run every schema change through their own migration tool. ``--wait``
retries the first connection for a bounded time, for a container that starts alongside
its database.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

import asyncpg

from failclosed.cli import load_settings
from failclosed.core.db import (
    DB_ERRORS,
    MigrationsNotFoundError,
    apply_migrations,
    load_migrations,
)
from failclosed.core.logging import configure_logging
from failclosed.core.settings import Settings

RETRY_INTERVAL_S = 1.0


async def _connect(settings: Settings, *, wait_s: float) -> asyncpg.Connection:
    deadline = time.monotonic() + wait_s
    while True:
        try:
            return await asyncpg.connect(settings.database_url, timeout=settings.db_connect_timeout_s)
        except (OSError, TimeoutError, asyncpg.CannotConnectNowError):
            # Not up yet (refused, starting, or timed out). Anything else, such as bad
            # credentials or a missing database, fails at once.
            if time.monotonic() + RETRY_INTERVAL_S > deadline:
                raise
            await asyncio.sleep(RETRY_INTERVAL_S)


async def _run(settings: Settings, directory: Path | None, *, wait_s: float = 0.0) -> list[str]:
    conn = await _connect(settings, wait_s=wait_s)
    try:
        return await apply_migrations(conn, directory, timeout_s=settings.db_statement_timeout_s)
    finally:
        await conn.close()


def _print_sql(directory: Path | None) -> None:
    for version, sql in load_migrations(directory):
        print(f"-- failclosed migration {version}\n{sql.rstrip()}\n")


def main(argv: list[str] | None = None) -> int:
    """Apply (or print) pending migrations.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``).

    Returns:
        0 on success; 1 when no migrations are found, the database cannot be reached or
        a migration fails.
    """
    parser = argparse.ArgumentParser(prog="failclosed-migrate", description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--dir", type=Path, default=None, help="folder of NNNN_*.sql files (default: the packaged migrations)"
    )
    parser.add_argument("--print-sql", action="store_true", help="print the SQL in order and exit")
    parser.add_argument(
        "--wait",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="keep retrying a refused connection for up to this long (default: 0, fail at once)",
    )
    args = parser.parse_args(argv)
    if args.wait < 0:
        parser.error("--wait must not be negative")
    try:
        if args.print_sql:
            _print_sql(args.dir)
            return 0
        configure_logging(json=False)
        settings = load_settings()
        if settings is None:
            return 2
        applied = asyncio.run(_run(settings, args.dir, wait_s=args.wait))
    except MigrationsNotFoundError as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    except DB_ERRORS as exc:
        print(f"migration failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"applied {len(applied)} migration(s)" + (f": {', '.join(applied)}" if applied else ""))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
