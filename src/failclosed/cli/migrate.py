"""Apply failclosed's SQL migrations in order.

``failclosed-migrate`` applies the migrations shipped inside the package to the
database in ``FAILCLOSED_DATABASE_URL`` (required: there is no default) and names the
database and schema it used. ``--dir`` points at another folder of ``NNNN_name.sql``
files. ``--print-sql`` prints the SQL instead of applying it, for projects that run every
schema change through their own migration tool; each migration is followed by the row
that records it in ``failclosed_schema_migrations``, so a later ``failclosed-migrate``
skips what the printed SQL applied. The printed SQL must run as the login role in
``FAILCLOSED_DATABASE_URL``, with the same ``search_path``: the tables belong to the role
that runs it, and nothing in it grants another role access to them. Applying and
printing both read ``FAILCLOSED_DB_APP_ROLE``, the role tenant reads run as. ``--wait``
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

from failclosed.cli import configure_cli_logging, load_settings
from failclosed.core.db import (
    DB_ERRORS,
    MIGRATIONS_TABLE,
    MIGRATIONS_TABLE_DDL,
    MigrationsNotFoundError,
    apply_migrations,
    load_migrations,
)
from failclosed.core.settings import Settings

RETRY_INTERVAL_S = 1.0
_NOTE = "failclosed migration "  # how apply_migrations names the version that failed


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


async def _run(
    settings: Settings, directory: Path | None, *, wait_s: float = 0.0
) -> tuple[list[str], str, str | None]:
    """Apply pending migrations; return them with the database and schema they went to."""
    conn = await _connect(settings, wait_s=wait_s)
    try:
        timeout = settings.db_statement_timeout_s
        applied = await apply_migrations(conn, directory, timeout_s=timeout, app_role=settings.db_app_role)
        database = await conn.fetchval("SELECT current_database()", timeout=timeout)
        schema = await conn.fetchval("SELECT current_schema()", timeout=timeout)
    finally:
        await conn.close()
    return applied, str(database), None if schema is None else str(schema)


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _print_sql(directory: Path | None, *, app_role: str) -> None:
    migrations = load_migrations(directory)
    print(
        "-- failclosed migrations, in order. Apply this file as the login role in\n"
        "-- FAILCLOSED_DATABASE_URL, with the search_path that URL sets: the tables belong to\n"
        "-- the role that runs it, and nothing here grants another role access to them. A DBA\n"
        "-- can apply it for that role with, for example:\n"
        "--   psql -v ON_ERROR_STOP=1 -c 'SET ROLE app' -c 'SET search_path = failclosed' -f failclosed.sql\n"
        "-- Bookkeeping: failclosed-migrate skips a version recorded here."
    )
    print(f"SET failclosed.app_role = {_literal(app_role)};")
    print(f"{MIGRATIONS_TABLE_DDL};\n")
    for version, sql in migrations:
        print(f"-- failclosed migration {version}\n{sql.rstrip()}")
        print(
            f"INSERT INTO {MIGRATIONS_TABLE} (version) VALUES ({_literal(version)}) "  # noqa: S608 - printed, quoted
            "ON CONFLICT (version) DO NOTHING;\n"
        )


def _report(exc: BaseException) -> None:
    """Print a server error's message, the migration it came from, its detail and its hint."""
    # The message alone, without the DETAIL and HINT lines str() appends: each follows once.
    message = getattr(exc, "message", None) or str(exc)
    notes = [note for note in getattr(exc, "__notes__", ()) if note.startswith(_NOTE)]
    failed = f"migration {notes[0].removeprefix(_NOTE)} failed" if notes else "migration failed"
    print(f"{failed}: {type(exc).__name__}: {message}", file=sys.stderr)
    for label in ("detail", "hint"):
        if text := getattr(exc, label, None):
            print(f"{label}: {text}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Apply (or print) pending migrations.

    Args:
        argv: Command-line arguments (defaults to ``sys.argv[1:]``).

    Returns:
        0 on success; 1 when no migrations are found, the database cannot be reached or
        a migration fails; 2 when the settings are refused.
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
            load_migrations(args.dir)  # a missing folder fails before the settings are read
            printing = load_settings()
            if printing is None:
                return 2
            _print_sql(args.dir, app_role=printing.db_app_role)
            return 0
        load_migrations(args.dir)  # a missing folder fails before anything connects
        configure_cli_logging()
        settings = load_settings("database_url")
        if settings is None:
            return 2
        applied, database, schema = asyncio.run(_run(settings, args.dir, wait_s=args.wait))
    except MigrationsNotFoundError as exc:
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    except DB_ERRORS as exc:
        _report(exc)
        return 1
    print(
        f"applied {len(applied)} migration(s)"
        + (f": {', '.join(applied)}" if applied else "")
        + f" (database {database!r}, schema {schema!r})"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
