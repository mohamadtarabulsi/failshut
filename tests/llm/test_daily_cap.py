"""Per-provider daily caps: reserve-then-settle in Redis, refuse when unreadable."""

import asyncio
import uuid
from decimal import Decimal

import pytest
import redis.asyncio as aioredis
from structlog.testing import capture_logs

from failclosed.core.clock import ManualClock
from failclosed.core.db import SingleConnectionSource
from failclosed.core.redis_atomic import CappedCounter
from failclosed.llm.daily_cap import DailyCap
from failclosed.llm.errors import DailyCapReachedError, DailyCapUnavailableError
from failclosed.llm.ledger import CostLedger, LedgerHold


def make(client: aioredis.Redis, prefix: str, clock: ManualClock, cap: str = "1.00") -> DailyCap:
    return DailyCap(
        CappedCounter(client, ttl_s=2 * 86_400),
        caps_usd={"fake": Decimal(cap)},
        key_prefix=prefix,
        clock=clock,
    )


async def test_refuses_once_the_cap_would_be_exceeded(
    redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    cap = make(redis, key_prefix, clock)
    first = await cap.reserve("fake", Decimal("0.60"))
    await cap.settle(first, Decimal("0.25"))
    assert await cap.spent_usd("fake") == Decimal("0.25")
    await cap.reserve("fake", Decimal("0.75"))
    with pytest.raises(DailyCapReachedError):
        await cap.reserve("fake", Decimal("0.000001"))
    with pytest.raises(DailyCapReachedError):
        await cap.reserve("unconfigured", Decimal("0.01"))


async def test_release_returns_the_reservation_and_a_new_day_starts_at_zero(
    redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    cap = make(redis, key_prefix, clock)
    held = await cap.reserve("fake", Decimal("1.00"))
    await cap.release(held)
    assert await cap.spent_usd("fake") == Decimal(0)
    await cap.reserve("fake", Decimal("1.00"))
    clock.advance(24 * 3600)
    assert await cap.spent_usd("fake") == Decimal(0)


async def test_unreadable_counter_refuses(dead_redis: aioredis.Redis, clock: ManualClock) -> None:
    with pytest.raises(DailyCapUnavailableError):
        await make(dead_redis, "x", clock).reserve("fake", Decimal("0.01"))


async def test_no_overshoot_under_concurrency(
    redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    cap = make(redis, key_prefix, clock, cap="10.00")

    async def attempt() -> bool:
        try:
            await cap.reserve("fake", Decimal("0.03"))
        except DailyCapReachedError:
            return False
        return True

    results = await asyncio.gather(*(attempt() for _ in range(500)))
    assert sum(results) == 333
    assert await cap.spent_usd("fake") == Decimal("9.99")


def test_a_daily_counter_must_outlive_its_day(redis: aioredis.Redis, clock: ManualClock) -> None:
    with pytest.raises(ValueError, match="shorter than"):
        DailyCap(CappedCounter(redis, ttl_s=3600), caps_usd={"fake": Decimal(1)}, clock=clock)


async def _reserve_row(ledger: CostLedger, clock: ManualClock, worst: str) -> LedgerHold:
    return await ledger.reserve(
        call_id=uuid.uuid4(),
        request_id=uuid.uuid4().hex,
        provider="fake",
        model="fake-model",
        tier="standard",
        worst_case_usd=Decimal(worst),
        input_token_bound=1,
        max_output_tokens=1,
        at=clock.now(),
        monthly_cap_usd=Decimal(100),
    )


async def test_a_rebuilt_counter_counts_rows_in_flight_once_and_can_take_one_back(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    ledger = CostLedger(db, timeout_s=5)
    cap = DailyCap(
        CappedCounter(redis, ttl_s=2 * 86_400),
        caps_usd={"fake": Decimal("1.00")},
        key_prefix=key_prefix,
        clock=clock,
        ledger=ledger,
    )
    first, second, third = [await _reserve_row(ledger, clock, worst) for worst in ("0.10", "0.20", "0.30")]
    with capture_logs() as logs:
        await cap.reserve("fake", Decimal("0.10"), attempt=first.attempt)
    assert await cap.spent_usd("fake") == Decimal("0.60"), "all three rows, each once"
    events = [(e["event"], e["log_level"], e["in_flight"]) for e in logs]
    assert events == [("daily_cap.counter_started", "info", 3)], "nothing settled yet: a new day"
    await cap.reserve("fake", Decimal("0.20"), attempt=second.attempt)
    assert await cap.spent_usd("fake") == Decimal("0.60"), "already counted"
    await cap.withdraw("fake", Decimal("0.30"), attempt=third.attempt)
    assert await cap.spent_usd("fake") == Decimal("0.30"), "an attempt that never reserves comes back out"
    await cap.withdraw("fake", Decimal("0.30"), attempt=third.attempt)
    await cap.withdraw("unconfigured", Decimal("0.30"), attempt=third.attempt)
    assert await cap.spent_usd("fake") == Decimal("0.30"), "once only, and only for a configured provider"


async def test_a_counted_attempt_over_the_cap_is_refused_and_comes_back_out(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    ledger = CostLedger(db, timeout_s=5)
    cap = DailyCap(
        CappedCounter(redis, ttl_s=2 * 86_400),
        caps_usd={"fake": Decimal("0.50")},
        key_prefix=key_prefix,
        clock=clock,
        ledger=ledger,
    )
    first, second = [await _reserve_row(ledger, clock, worst) for worst in ("0.30", "0.40")]
    with pytest.raises(DailyCapReachedError):
        await cap.reserve("fake", Decimal("0.40"), attempt=second.attempt)
    assert await cap.spent_usd("fake") == Decimal("0.30"), "the refused attempt holds nothing"
    await cap.reserve("fake", Decimal("0.30"), attempt=first.attempt)
    assert await cap.spent_usd("fake") == Decimal("0.30")
