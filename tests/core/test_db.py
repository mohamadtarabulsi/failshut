"""Migrations ship in the package, apply once, are recorded, and refuse an empty run."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
import pytest

from failclosed.core.db import (
    _MIGRATION_LOCK_KEY,
    MIGRATIONS_TABLE,
    MigrationsNotFoundError,
    apply_migrations,
    load_migrations,
    packaged_migrations,
)
from tests.conftest import CONNECT_TIMEOUT_S, DATABASE_URL, MIGRATIONS


async def test_migrations_are_idempotent(db_conn: asyncpg.Connection) -> None:
    names = [name for name, _ in load_migrations(MIGRATIONS)]
    assert names == sorted(names)
    assert await apply_migrations(db_conn, timeout_s=30) == [], "the packaged set is the default"
    # A subset, not equality: a database shared with a newer checkout may hold more.
    rows = await db_conn.fetch(f"SELECT version FROM {MIGRATIONS_TABLE}")  # noqa: S608 - constant name
    applied = {row["version"] for row in rows}
    assert set(names) <= applied


def test_migrations_are_inside_the_package() -> None:
    folder = packaged_migrations()
    assert folder.parent.name == "failclosed"
    assert len(load_migrations()) >= 6


@pytest.mark.parametrize("name", ["missing", "empty"])
async def test_a_folder_without_migrations_refuses_instead_of_reporting_success(
    db_conn: asyncpg.Connection, tmp_path: Path, name: str
) -> None:
    folder = tmp_path / name
    if name == "empty":
        folder.mkdir()
    with pytest.raises(MigrationsNotFoundError):
        await apply_migrations(db_conn, folder, timeout_s=30)


@asynccontextmanager
async def _empty_database() -> AsyncIterator[str]:
    """A database with nothing in it, not even the bookkeeping table; dropped afterwards."""
    name = f"failclosed_scratch_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        yield DATABASE_URL.rsplit("/", 1)[0] + "/" + name
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close(timeout=CONNECT_TIMEOUT_S)


async def test_a_first_run_creates_even_the_bookkeeping_table_under_the_lock() -> None:
    """Two first runs at once would both create the table, and one would fail."""
    async with _empty_database() as url:
        holder = await asyncpg.connect(url, timeout=CONNECT_TIMEOUT_S)
        runner = await asyncpg.connect(url, timeout=CONNECT_TIMEOUT_S)
        try:
            await holder.execute("SELECT pg_advisory_lock($1)", _MIGRATION_LOCK_KEY)  # another run's
            run = asyncio.create_task(apply_migrations(runner, timeout_s=30))
            await asyncio.sleep(0.5)
            made = await holder.fetchval("SELECT to_regclass($1) IS NOT NULL", MIGRATIONS_TABLE)
            assert (made, run.done()) == (False, False), "it waits for the lock before creating anything"
            await holder.execute("SELECT pg_advisory_unlock($1)", _MIGRATION_LOCK_KEY)
            assert len(await asyncio.wait_for(run, timeout=30)) == len(load_migrations())
        finally:
            await holder.close(timeout=CONNECT_TIMEOUT_S)
            await runner.close(timeout=CONNECT_TIMEOUT_S)


async def test_runs_started_together_on_an_empty_database_all_succeed() -> None:
    async with _empty_database() as url:
        conns = [await asyncpg.connect(url, timeout=CONNECT_TIMEOUT_S) for _ in range(3)]
        try:
            runs = await asyncio.gather(*(apply_migrations(conn, timeout_s=30) for conn in conns))
        finally:
            for conn in conns:
                await conn.close(timeout=CONNECT_TIMEOUT_S)
    assert sorted(version for run in runs for version in run) == [name for name, _ in load_migrations()]
