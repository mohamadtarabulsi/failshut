"""Global spend cap: durable ledger trips a flag that every client honours until an operator clears it."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal

import asyncpg
import pytest
import redis.asyncio as aioredis

from failclosed.core.clock import ManualClock
from failclosed.core.db import SingleConnectionSource
from failclosed.llm.errors import SpendCapEngagedError, SpendFlagUnavailableError
from failclosed.llm.ledger import CostLedger, LedgerEntry
from failclosed.llm.spend_cap import OperatorRequiredError, SpendCapGuard
from failclosed.llm.types import Usage


def guard(
    db: SingleConnectionSource, client: aioredis.Redis, prefix: str, clock: ManualClock
) -> SpendCapGuard:
    ledger = CostLedger(db, timeout_s=5)
    return SpendCapGuard(
        db, client, ledger, monthly_cap_usd=Decimal("5"), timeout_s=5, key_prefix=prefix, clock=clock
    )


async def record(db: SingleConnectionSource, request_id: str, cost: str, at: datetime) -> bool:
    return await CostLedger(db, timeout_s=5).record(
        LedgerEntry(
            request_id,
            "fake",
            "model-a",
            "standard",
            Usage(input_tokens=1, output_tokens=1),
            Decimal(cost),
            at,
        )
    )


async def test_ledger_spend_trips_the_flag_and_every_client_refuses(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    worker_a = guard(db, redis, key_prefix, clock)
    worker_b = guard(db, redis, key_prefix, clock)
    await worker_a.check()
    await record(db, "req-00000001", "4.99", clock.now())
    assert await worker_a.evaluate() == Decimal("4.99")
    await worker_b.check()
    await record(db, "req-00000002", "0.01", clock.now())
    await worker_a.evaluate()
    for worker in (worker_a, worker_b):
        with pytest.raises(SpendCapEngagedError):
            await worker.check()


async def test_duplicate_ledger_row_counts_once(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    cap = guard(db, redis, key_prefix, clock)
    for _ in range(3):
        await record(db, "req-dup-0001", "3.00", clock.now())
    assert await cap.evaluate() == Decimal("3.00")
    await cap.check()


async def test_clearing_needs_an_operator_and_rollover_never_clears(
    db: SingleConnectionSource,
    db_conn: asyncpg.Connection,
    redis: aioredis.Redis,
    key_prefix: str,
    clock: ManualClock,
) -> None:
    cap = guard(db, redis, key_prefix, clock)
    await record(db, "req-00000001", "6.00", clock.now())
    await cap.evaluate()
    clock.set_wall(datetime(2026, 2, 1, 0, 1, tzinfo=UTC))
    assert await cap.evaluate() == Decimal(0)
    assert await cap.is_engaged(), "a new month must not silently resume spending"
    for operator, reason in (("", "fixed"), ("ops-oncall", " ")):
        with pytest.raises(OperatorRequiredError):
            await cap.clear(operator=operator, reason=reason)
    await cap.clear(operator="ops-oncall", reason="budget raised")
    await cap.check()
    actions = await db_conn.fetch("SELECT action, actor FROM spend_cap_events ORDER BY id")
    assert [(r["action"], r["actor"]) for r in actions] == [
        ("engage", "spend-cap-evaluator"),
        ("clear", "ops-oncall"),
    ]


async def test_lost_redis_key_rehydrates_from_the_durable_row(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    cap = guard(db, redis, key_prefix, clock)
    assert await cap.engage(reason="test", actor="tester") == (), "both writes landed"
    await redis.delete(f"{key_prefix}:spendcap:global")
    with pytest.raises(SpendCapEngagedError):
        await cap.check()


async def test_engage_reports_a_failed_write_and_still_makes_the_other(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, dead_redis: aioredis.Redis, clock: ManualClock
) -> None:
    cap = guard(db, dead_redis, "x", clock)
    assert await cap.engage(reason="drill", actor="ops-oncall") == ("redis (ConnectionError)",)
    row = await db_conn.fetchrow("SELECT engaged, changed_by FROM spend_cap_flags WHERE scope = 'global'")
    assert row is not None
    assert (row["engaged"], row["changed_by"]) == (True, "ops-oncall")


async def test_unknown_flag_value_refuses(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    await redis.set(f"{key_prefix}:spendcap:global", "maybe")
    with pytest.raises(SpendCapEngagedError):
        await guard(db, redis, key_prefix, clock).check()


async def test_unreadable_redis_refuses(
    db: SingleConnectionSource, dead_redis: aioredis.Redis, clock: ManualClock
) -> None:
    cap = guard(db, dead_redis, "x", clock)
    with pytest.raises(SpendFlagUnavailableError):
        await cap.check()
    assert await cap.is_engaged()


class FlakySource:
    """A connection source that fails while ``down`` is set (Postgres unreachable)."""

    def __init__(self, inner: SingleConnectionSource) -> None:
        self.inner = inner
        self.down = False

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        if self.down:
            raise OSError("postgres unreachable")
        async with self.inner.acquire() as conn:
            yield conn


async def test_an_engage_postgres_missed_keeps_refusing_until_it_is_recorded(
    db: SingleConnectionSource,
    db_conn: asyncpg.Connection,
    redis: aioredis.Redis,
    key_prefix: str,
    clock: ManualClock,
) -> None:
    source = FlakySource(db)
    cap = SpendCapGuard(
        source,  # type: ignore[arg-type]
        redis,
        CostLedger(db, timeout_s=5),
        monthly_cap_usd=Decimal(5),
        timeout_s=5,
        key_prefix=key_prefix,
        clock=clock,
    )
    source.down = True
    assert await cap.engage(reason="month reached", actor="gateway") == ("postgres (OSError)",)
    await redis.delete(f"{key_prefix}:spendcap:global")  # Redis restarts without persistence
    with pytest.raises(SpendCapEngagedError, match="not yet recorded"):
        await cap.check()
    source.down = False
    with pytest.raises(SpendCapEngagedError):
        await cap.check()  # the retried write lands, and the durable row now refuses
    assert await db_conn.fetchval("SELECT engaged FROM spend_cap_flags WHERE scope = 'global'") is True
