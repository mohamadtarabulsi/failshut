"""Shared fixtures over real Postgres and Redis; unreachable infra fails the run."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import redis.asyncio as aioredis
from redis.exceptions import RedisError

from agentfuse.core.clock import ManualClock
from agentfuse.core.db import DB_ERRORS, SingleConnectionSource, apply_migrations, packaged_migrations
from agentfuse.core.redis_client import make_redis

ROOT = Path(__file__).resolve().parents[1]
# Test the migrations the installed package ships.
MIGRATIONS = packaged_migrations()

DATABASE_URL = os.environ.get(
    "AGENTFUSE_TEST_DATABASE_URL", "postgresql://agentfuse:agentfuse@localhost:5432/agentfuse_test"
)
REDIS_URL = os.environ.get("AGENTFUSE_TEST_REDIS_URL", "redis://localhost:6379/15")
CONNECT_TIMEOUT_S = 5.0

# Nothing listens on this port.
DEAD_REDIS_URL = "redis://localhost:1/0"


# Tables whose committed rows would change what the tests count.
STATE_TABLES = (
    "llm_cost_ledger",
    "llm_spend_months",
    "tool_audit",
    "kill_switch_events",
    "tenant_accounts",
    "breaker_transitions",
    "spend_cap_events",
    "spend_cap_flags",
    "llm_budget_alerts",
)

# Month totals rows stay at zero after their rows are deleted.
COMMITTED = {"llm_spend_months": "spent_usd <> 0 OR reserved_usd <> 0"}


class SharedDatabaseError(RuntimeError):
    """The test database holds committed rows, so it is not dedicated to the suite."""


async def _prepare_infra() -> None:
    conn = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    try:
        await apply_migrations(conn, MIGRATIONS, timeout_s=30.0)
        used = [
            t
            for t in STATE_TABLES
            if await conn.fetchval(f"SELECT EXISTS (SELECT 1 FROM {t} WHERE {COMMITTED.get(t, 'true')})")  # noqa: S608 - constants
        ]
        if used:
            raise SharedDatabaseError(f"committed rows in {', '.join(used)}")
    finally:
        await conn.close(timeout=CONNECT_TIMEOUT_S)
    client = make_redis(REDIS_URL, socket_timeout_s=CONNECT_TIMEOUT_S, connect_timeout_s=CONNECT_TIMEOUT_S)
    try:
        await client.ping()
    finally:
        await client.aclose()


def pytest_sessionstart(session: pytest.Session) -> None:
    """Fail the run, never skip it, when Postgres or Redis is unreachable."""
    try:
        asyncio.run(_prepare_infra())
    except SharedDatabaseError as exc:
        pytest.exit(
            f"the test database must be dedicated to the suite and empty ({exc}): {DATABASE_URL}. "
            "Point AGENTFUSE_TEST_DATABASE_URL at its own database (drop and recreate it to reset).",
            returncode=3,
        )
    except (*DB_ERRORS, RedisError) as exc:
        pytest.exit(
            f"real infrastructure required: cannot reach Postgres ({DATABASE_URL}) or Redis ({REDIS_URL}): "
            f"{type(exc).__name__}: {exc}. Start them with `make up`.",
            returncode=3,
        )


@pytest.fixture(autouse=True)
def no_outside_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the shell's ``AGENTFUSE_*`` settings, except ``AGENTFUSE_TEST_*``."""
    for name in list(os.environ):
        if name.startswith("AGENTFUSE_") and not name.startswith("AGENTFUSE_TEST_"):
            monkeypatch.delenv(name)


@pytest.fixture
async def db_conn() -> AsyncIterator[asyncpg.Connection]:
    """One connection inside a transaction that is always rolled back."""
    conn = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    tx = conn.transaction()
    await tx.start()
    try:
        yield conn
    finally:
        await tx.rollback()
        await conn.close(timeout=CONNECT_TIMEOUT_S)


@pytest.fixture
def db(db_conn: asyncpg.Connection) -> SingleConnectionSource:
    """The test connection as a connection source."""
    return SingleConnectionSource(db_conn)


@pytest.fixture
async def scratch_database() -> AsyncIterator[str]:
    """A fresh migrated database for a test that commits; dropped afterwards."""
    name = f"agentfuse_scratch_{uuid.uuid4().hex[:12]}"
    admin = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        url = DATABASE_URL.rsplit("/", 1)[0] + "/" + name
        conn = await asyncpg.connect(url, timeout=CONNECT_TIMEOUT_S)
        try:
            await apply_migrations(conn, MIGRATIONS, timeout_s=30.0)
        finally:
            await conn.close(timeout=CONNECT_TIMEOUT_S)
        yield url
    finally:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.close(timeout=CONNECT_TIMEOUT_S)


async def backends(database_url: str) -> int:
    """Count the connections open to a database, other than the one asking."""
    conn = await asyncpg.connect(database_url, timeout=CONNECT_TIMEOUT_S)
    try:
        count = await conn.fetchval(
            "SELECT count(*) FROM pg_stat_activity"
            " WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
    finally:
        await conn.close(timeout=CONNECT_TIMEOUT_S)
    return int(count)


@pytest.fixture
def key_prefix() -> str:
    """A Redis key namespace unique to this test."""
    return f"test:{uuid.uuid4().hex[:12]}"


@pytest.fixture
async def redis(key_prefix: str) -> AsyncIterator[aioredis.Redis]:
    """Redis on the test DB; every key under this test's prefix is deleted afterwards."""
    client = make_redis(REDIS_URL, socket_timeout_s=2.0, connect_timeout_s=2.0)
    try:
        yield client
    finally:
        keys = [key async for key in client.scan_iter(match=f"{key_prefix}:*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


@pytest.fixture
async def dead_redis() -> AsyncIterator[aioredis.Redis]:
    """A Redis client that cannot connect."""
    client = make_redis(DEAD_REDIS_URL, socket_timeout_s=0.2, connect_timeout_s=0.2)
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
def clock() -> ManualClock:
    """A manual clock starting 2026-01-15 12:00 UTC."""
    return ManualClock()
