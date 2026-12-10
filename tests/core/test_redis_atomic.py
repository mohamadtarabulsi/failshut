"""The Lua check-and-increment counter against real Redis."""

import asyncio

import pytest
import redis.asyncio as aioredis

from failclosed.core.redis_atomic import CappedCounter, CounterUnavailableError


async def test_reserve_admits_up_to_the_cap_and_refuses_beyond(
    redis: aioredis.Redis, key_prefix: str
) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:c"
    assert (await counter.reserve(key, 60, 100)).admitted
    refused = await counter.reserve(key, 41, 100)
    assert not refused.admitted
    assert refused.total == 60
    assert (await counter.reserve(key, 40, 100)).total == 100
    assert await redis.ttl(key) > 0


async def test_release_never_goes_below_zero(redis: aioredis.Redis, key_prefix: str) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:c"
    await counter.reserve(key, 10, 100)
    assert await counter.release(key, 50) == 0


async def test_concurrent_reservations_never_overshoot(redis: aioredis.Redis, key_prefix: str) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:c"
    results = await asyncio.gather(*(counter.reserve(key, 7, 100) for _ in range(200)))
    assert sum(r.admitted for r in results) == 14
    assert await counter.read(key) == 98


async def test_corrupt_value_refuses(redis: aioredis.Redis, key_prefix: str) -> None:
    key = f"{key_prefix}:c"
    await redis.set(key, "not-a-number")
    with pytest.raises(CounterUnavailableError):
        await CappedCounter(redis, ttl_s=60).reserve(key, 1, 100)


async def test_unreachable_redis_refuses(dead_redis: aioredis.Redis) -> None:
    with pytest.raises(CounterUnavailableError):
        await CappedCounter(dead_redis, ttl_s=60).reserve("x", 1, 100)
