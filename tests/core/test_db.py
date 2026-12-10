"""Migrations apply once and are recorded."""

import asyncpg

from failclosed.core.db import apply_migrations, load_migrations
from tests.conftest import MIGRATIONS


async def test_migrations_are_idempotent(db_conn: asyncpg.Connection) -> None:
    names = [name for name, _ in load_migrations(MIGRATIONS)]
    assert names == sorted(names)
    assert await apply_migrations(db_conn, MIGRATIONS, timeout_s=30) == []
    applied = await db_conn.fetchval("SELECT count(*) FROM schema_migrations")
    assert applied == len(names)
