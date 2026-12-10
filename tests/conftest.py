"""Shared fixtures. Tests that touch state run against real Postgres and Redis.

If either service is unreachable the whole run FAILS (exit code 3). It never skips:
a suite that quietly skips its database tests reports green while proving nothing.

* ``db``: one connection per test inside a transaction that is rolled back afterwards,
  wrapped as a :class:`ConnectionSource` so production code runs unchanged.
* ``redis``: Redis DB 15 (configurable) with a per-test key prefix, cleaned up afterwards.
"""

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

from failclosed.core.clock import ManualClock
from failclosed.core.db import DB_ERRORS, SingleConnectionSource, apply_migrations, packaged_migrations
from failclosed.core.redis_client import make_redis

ROOT = Path(__file__).resolve().parents[1]
# The migrations the installed package ships: the suite tests what a user gets.
MIGRATIONS = packaged_migrations()

DATABASE_URL = os.environ.get(
    "FAILCLOSED_TEST_DATABASE_URL", "postgresql://failclosed:failclosed@localhost:5432/failclosed_test"
)
REDIS_URL = os.environ.get("FAILCLOSED_TEST_REDIS_URL", "redis://localhost:6379/15")
CONNECT_TIMEOUT_S = 5.0

# A port nothing listens on: used to prove that unreachable state refuses.
DEAD_REDIS_URL = "redis://localhost:1/0"


async def _prepare_infra() -> None:
    conn = await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)
    try:
        await apply_migrations(conn, MIGRATIONS, timeout_s=30.0)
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
    except (*DB_ERRORS, RedisError) as exc:
        pytest.exit(
            f"real infrastructure required: cannot reach Postgres ({DATABASE_URL}) or Redis ({REDIS_URL}): "
            f"{type(exc).__name__}: {exc}. Start them with `make up`.",
            returncode=3,
        )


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
