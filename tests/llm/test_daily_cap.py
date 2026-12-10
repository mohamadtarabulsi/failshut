"""Per-provider daily caps: reserve-then-settle in Redis, refuse when unreadable."""

import asyncio
from decimal import Decimal

import pytest
import redis.asyncio as aioredis

from failclosed.core.clock import ManualClock
from failclosed.core.redis_atomic import CappedCounter
from failclosed.llm.daily_cap import DailyCap
from failclosed.llm.errors import DailyCapReachedError, DailyCapUnavailableError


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
