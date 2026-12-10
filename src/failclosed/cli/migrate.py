"""Apply failclosed's SQL migrations in order.

``failclosed-migrate`` applies the migrations shipped inside the package to the
database in ``FAILCLOSED_DATABASE_URL``. ``--dir`` points at another folder of
``NNNN_name.sql`` files. ``--print-sql`` prints the SQL instead of applying it, for
projects that run every schema change through their own migration tool.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import asyncpg

from failclosed.core.db import (
    DB_ERRORS,
    MigrationsNotFoundError,
    apply_migrations,
    load_migrations,
)
from failclosed.core.logging import configure_logging
from failclosed.core.settings import Settings


async def _run(settings: Settings, directory: Path | None) -> list[str]:
    conn = await asyncpg.connect(settings.database_url, timeout=settings.db_connect_timeout_s)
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
    args = parser.parse_args(argv)
    try:
        if args.print_sql:
            _print_sql(args.dir)
            return 0
        configure_logging(json=False)
        applied = asyncio.run(_run(Settings.from_env(), args.dir))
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
