"""Apply the SQL migrations in order: ``failclosed-migrate [--dir migrations]``."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import asyncpg

from failclosed.core.db import DB_ERRORS, apply_migrations
from failclosed.core.logging import configure_logging
from failclosed.core.settings import Settings


async def _run(settings: Settings, directory: Path) -> list[str]:
    conn = await asyncpg.connect(settings.database_url, timeout=settings.db_connect_timeout_s)
    try:
        return await apply_migrations(conn, directory, timeout_s=settings.db_statement_timeout_s)
    finally:
        await conn.close()


def main(argv: list[str] | None = None) -> int:
    """Apply pending migrations.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``).

    Returns:
        0 on success, 1 when the database cannot be reached or a migration fails.
    """
    parser = argparse.ArgumentParser(prog="failclosed-migrate", description=__doc__)
    parser.add_argument("--dir", type=Path, default=Path("migrations"), help="directory of NNNN_*.sql files")
    args = parser.parse_args(argv)
    configure_logging(json=False)
    try:
        applied = asyncio.run(_run(Settings.from_env(), args.dir))
    except DB_ERRORS as exc:
        print(f"migration failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"applied {len(applied)} migration(s)" + (f": {', '.join(applied)}" if applied else ""))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
