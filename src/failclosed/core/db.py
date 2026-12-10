"""Postgres plumbing: connection sources, explicit timeouts, and a migration runner.

Components never hold a pool directly. They take a :class:`ConnectionSource` and
borrow a connection for one unit of work. Production passes :class:`PoolSource`;
tests pass :class:`SingleConnectionSource`, wrapping one connection inside a
transaction that is rolled back after the test.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from importlib.resources import files
from pathlib import Path
from typing import Protocol, cast

import asyncpg
import structlog

from failclosed.core.settings import DEFAULT_APP_ROLE

logger = structlog.get_logger(__name__)

DB_ERRORS: tuple[type[Exception], ...] = (
    asyncpg.PostgresError,
    asyncpg.InterfaceError,
    OSError,
    TimeoutError,
)
"""Errors that mean "the database could not answer". Callers that fail closed catch these."""


class ConnectionSource(Protocol):
    """Lends a connection for one unit of work."""

    def acquire(self) -> AbstractAsyncContextManager[asyncpg.Connection]:
        """Borrow a connection."""
        ...


class PoolSource:
    """Borrows connections from an asyncpg pool, with an acquire timeout."""

    def __init__(self, pool: asyncpg.Pool, *, acquire_timeout_s: float) -> None:
        """Wrap a pool.

        Args:
            pool: The asyncpg pool.
            acquire_timeout_s: Longest wait for a free connection.
        """
        self._pool = pool
        self._timeout = acquire_timeout_s

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Borrow a pooled connection.

        Yields:
            A connection, returned to the pool on exit.
        """
        async with self._pool.acquire(timeout=self._timeout) as conn:
            # PoolConnectionProxy forwards every Connection method.
            yield cast(asyncpg.Connection, conn)


class SingleConnectionSource:
    """Lends one connection, serializing borrowers with a lock.

    asyncpg runs one statement per connection at a time; the lock lets several
    tasks share the connection safely. Borrowing is not re-entrant.
    """

    def __init__(self, conn: asyncpg.Connection) -> None:
        """Wrap a connection.

        Args:
            conn: The connection to lend.
        """
        self._conn = conn
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Borrow the connection.

        Yields:
            The wrapped connection.
        """
        async with self._lock:
            yield self._conn


class DirectSource:
    """Opens a fresh connection per borrow: for short-lived commands, not servers.

    Nothing connects until a statement is needed, so a command that writes Redis first
    can still do so while Postgres is down.
    """

    def __init__(self, dsn: str, *, connect_timeout_s: float, statement_timeout_s: float) -> None:
        """Remember how to connect.

        Args:
            dsn: Postgres connection string.
            connect_timeout_s: Timeout for establishing the connection.
            statement_timeout_s: Default timeout for each statement.

        Raises:
            ValueError: ``dsn`` is empty.
        """
        self._dsn = _require_dsn(dsn)
        self._connect_timeout = connect_timeout_s
        self._statement_timeout = statement_timeout_s

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        """Connect, lend, close.

        Yields:
            A new connection.
        """
        conn = await asyncpg.connect(
            self._dsn, timeout=self._connect_timeout, command_timeout=self._statement_timeout
        )
        try:
            yield conn
        finally:
            await conn.close(timeout=self._connect_timeout)


def _require_dsn(dsn: str) -> str:
    """Refuse an empty connection string: asyncpg would fall back to libpq's defaults."""
    if not dsn.strip():
        raise ValueError("no Postgres URL given: set FAILCLOSED_DATABASE_URL (there is no default)")
    return dsn


async def create_pool(
    dsn: str, *, connect_timeout_s: float, statement_timeout_s: float, max_size: int = 10
) -> asyncpg.Pool:
    """Create an asyncpg pool with explicit connect and statement timeouts.

    Args:
        dsn: Postgres connection string.
        connect_timeout_s: Timeout for establishing each connection.
        statement_timeout_s: Default timeout for each statement.
        max_size: Pool size.

    Returns:
        A ready pool.

    Raises:
        ValueError: ``dsn`` is empty.
    """
    pool = await asyncpg.create_pool(
        _require_dsn(dsn),
        min_size=1,
        max_size=max_size,
        timeout=connect_timeout_s,
        command_timeout=statement_timeout_s,
    )
    if pool is None:  # pragma: no cover - asyncpg returns a pool or raises
        raise RuntimeError("asyncpg returned no pool")
    return pool


# Named for this package so it cannot collide with a host project's own migration table.
MIGRATIONS_TABLE = "failclosed_schema_migrations"
MIGRATIONS_TABLE_DDL = f"""CREATE TABLE IF NOT EXISTS {MIGRATIONS_TABLE} (
    version    text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)"""
"""Creates the table that records applied versions (``failclosed-migrate --print-sql`` prints it)."""
_MIGRATION_LOCK_KEY = 0x6661696C  # arbitrary constant for pg_advisory_xact_lock

# Every migration creates its tables in the first schema on the search_path, which needs
# USAGE and CREATE there even when the tables exist. Without them Postgres says only
# "permission denied for schema", so this names the role and the statement a DBA runs.
# A schema the role may not use is not its current_schema(), so the search_path is read
# for the first schema that exists.
_SCHEMA_CHECK = """
DO $check$
DECLARE
    target text := current_schema();
    entry text;
BEGIN
    IF target IS NULL THEN
        FOREACH entry IN ARRAY string_to_array(current_setting('search_path'), ',') LOOP
            BEGIN
                target := (parse_ident(btrim(entry)))[1];
            EXCEPTION WHEN invalid_parameter_value THEN
                target := NULL;
            END;
            IF target = '$user' THEN
                target := current_user;
            END IF;
            EXIT WHEN EXISTS (SELECT FROM pg_namespace WHERE nspname = target);
            target := NULL;
        END LOOP;
    END IF;
    IF target IS NULL THEN
        RAISE EXCEPTION 'no schema on the search_path (%) exists', current_setting('search_path')
            USING ERRCODE = 'invalid_schema_name',
                  HINT = 'Create the schema that FAILCLOSED_DATABASE_URL names, then migrate again.';
    END IF;
    IF NOT (has_schema_privilege(target, 'USAGE') AND has_schema_privilege(target, 'CREATE')) THEN
        RAISE EXCEPTION 'role % may not create tables in schema %', current_user, target
            USING ERRCODE = 'insufficient_privilege',
                  HINT = format('A DBA runs: GRANT USAGE, CREATE ON SCHEMA %I TO %I; then migrate again.',
                                target, current_user);
    END IF;
END
$check$"""


class MigrationsNotFoundError(FileNotFoundError):
    """The migrations directory is missing or holds no ``*.sql`` files."""


def packaged_migrations() -> Path:
    """Return the directory of SQL migrations shipped inside the package.

    Returns:
        The ``failclosed/migrations`` directory of the installed package.
    """
    return Path(str(files("failclosed") / "migrations"))


def load_migrations(directory: Path | None = None) -> list[tuple[str, str]]:
    """Read ``*.sql`` files in name order.

    Args:
        directory: Folder holding ``NNNN_name.sql`` files; the packaged migrations by default.

    Returns:
        ``(version, sql)`` pairs.

    Raises:
        MigrationsNotFoundError: The folder is missing or empty. An empty migration run
            must not look like success.
    """
    folder = packaged_migrations() if directory is None else directory
    paths = sorted(folder.glob("*.sql")) if folder.is_dir() else []
    if not paths:
        raise MigrationsNotFoundError(f"no *.sql migrations in {folder}")
    return [(path.stem, path.read_text(encoding="utf-8")) for path in paths]


async def apply_migrations(
    conn: asyncpg.Connection,
    directory: Path | None = None,
    *,
    timeout_s: float,
    app_role: str = DEFAULT_APP_ROLE,
) -> list[str]:
    """Apply every migration that has not been applied yet.

    Files run in name order, each in its own transaction, under an advisory lock so
    two processes starting together do not race; the bookkeeping table is created under
    the same lock. Applied versions are recorded in ``failclosed_schema_migrations``. A
    failing migration's error carries a note naming its version. First, the schema the
    tables go to (the first on the search_path) must exist and the role must hold USAGE
    and CREATE on it; otherwise the error's hint names the ``GRANT`` a DBA runs.

    Args:
        conn: A connection with DDL rights.
        directory: Folder holding ``NNNN_name.sql`` files; the packaged migrations by default.
        timeout_s: Timeout per statement batch.
        app_role: The role tenant reads run as (``FAILCLOSED_DB_APP_ROLE``), passed to the
            migrations in the session setting ``failclosed.app_role``.

    Returns:
        The versions applied by this call.

    Raises:
        asyncpg.InvalidSchemaNameError: No schema on the search_path exists.
        asyncpg.InsufficientPrivilegeError: The role may not create tables in that schema.
    """
    migrations = load_migrations(directory)
    await conn.execute(_SCHEMA_CHECK, timeout=timeout_s)
    await conn.execute("SELECT set_config('failclosed.app_role', $1, false)", app_role, timeout=timeout_s)
    async with conn.transaction():
        # Two first runs at once would otherwise both try to create the table, and one fails.
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _MIGRATION_LOCK_KEY, timeout=timeout_s)
        await conn.execute(MIGRATIONS_TABLE_DDL, timeout=timeout_s)
    applied: list[str] = []
    for version, sql in migrations:
        try:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", _MIGRATION_LOCK_KEY, timeout=timeout_s)
                done = await conn.fetchval(
                    f"SELECT 1 FROM {MIGRATIONS_TABLE} WHERE version = $1",  # noqa: S608 - constant name
                    version,
                    timeout=timeout_s,
                )
                if done:
                    continue
                await conn.execute(sql, timeout=timeout_s)
                await conn.execute(
                    f"INSERT INTO {MIGRATIONS_TABLE} (version) VALUES ($1)",  # noqa: S608 - constant name
                    version,
                    timeout=timeout_s,
                )
        except Exception as exc:
            exc.add_note(f"failclosed migration {version}")  # failclosed-migrate prints it
            raise
        applied.append(version)
        logger.info("db.migration_applied", version=version)
    return applied
