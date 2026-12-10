"""Migrations apply once and are recorded."""

import asyncpg

from failclosed.core.db import apply_migrations, load_migrations
from tests.conftest import MIGRATIONS


async def test_migrations_are_idempotent(db_conn: asyncpg.Connection) -> None:
    names = [name for name, _ in load_migrations(MIGRATIONS)]
    assert names == sorted(names)
    assert await apply_migrations(db_conn, MIGRATIONS, timeout_s=30) == []
    # A subset, not equality: a database shared with a newer checkout may hold more.
    applied = {row["version"] for row in await db_conn.fetch("SELECT version FROM schema_migrations")}
    assert set(names) <= applied
