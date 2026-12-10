"""The Lua check-and-increment counter against real Redis."""

import asyncio

import pytest
import redis.asyncio as aioredis

from failclosed.core.redis_atomic import COUNTED_SUFFIX, SEEDED_MARKER, CappedCounter, CounterUnavailableError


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


async def test_a_required_key_is_reported_missing_then_seeded_once(
    redis: aioredis.Redis, key_prefix: str
) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:seeded"
    missing = await counter.reserve(key, 5, 100, require_existing=True)
    assert missing.missing
    assert not missing.admitted
    assert await redis.get(key) is None, "nothing is written for a missing key"
    assert await counter.seed(key, 90)
    assert not await counter.seed(key, 0), "a second writer does not overwrite the seed"
    assert (await counter.reserve(key, 5, 100, require_existing=True)).total == 95
    assert 0 < await redis.ttl(key) <= 60


async def test_adjust_never_creates_a_missing_key(redis: aioredis.Redis, key_prefix: str) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:adjusted"
    assert await counter.adjust(key, 7) is None
    assert await redis.get(key) is None, "a partial figure would re-arm the cap"
    await counter.seed(key, 10)
    assert await counter.adjust(key, -3) == 7
    assert await counter.adjust(key, -30) == 0, "floored at zero"
    assert 0 < await redis.ttl(key) <= 60, "the TTL is kept"


async def test_a_member_the_seed_counted_adds_nothing_and_leaves_the_set(
    redis: aioredis.Redis, key_prefix: str
) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:counted"
    assert await counter.seed(key, 30, counted=["call-a", "call-b"])
    assert await redis.smembers(key + COUNTED_SUFFIX) == {"call-a", "call-b", SEEDED_MARKER}
    assert 0 < await redis.ttl(key + COUNTED_SUFFIX) <= 60
    admitted = await counter.reserve(key, 10, 100, require_existing=True, member="call-a")
    assert (admitted.admitted, admitted.total) == (True, 30), "the seed already counts it"
    again = await counter.reserve(key, 10, 100, require_existing=True, member="call-a")
    assert (again.admitted, again.total) == (True, 40), "counted once: a second reservation adds"
    other = await counter.reserve(key, 10, 100, require_existing=True, member="call-c")
    assert (other.admitted, other.total) == (True, 50), "a member the seed did not count adds"
    assert await redis.smembers(key + COUNTED_SUFFIX) == {"call-b", SEEDED_MARKER}


async def test_a_counted_member_that_is_refused_comes_back_out(
    redis: aioredis.Redis, key_prefix: str
) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:over"
    await counter.seed(key, 120, counted=["call-a"])
    refused = await counter.reserve(key, 40, 100, require_existing=True, member="call-a")
    assert (refused.admitted, refused.total) == (False, 80), "a refused call holds nothing"
    assert await redis.get(key) == "80"
    assert 0 < await redis.ttl(key) <= 60, "the TTL is kept"


async def test_withdraw_takes_out_only_a_member_the_seed_counted(
    redis: aioredis.Redis, key_prefix: str
) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:withdrawn"
    await counter.seed(key, 50, counted=["call-a"])
    assert not await counter.withdraw(key, "call-b", 20), "not counted: nothing changes"
    assert await redis.get(key) == "50"
    assert await counter.withdraw(key, "call-a", 20)
    assert await redis.get(key) == "30"
    assert not await counter.withdraw(key, "call-a", 20), "once only"
    assert await redis.get(key) == "30"


async def test_a_new_seed_replaces_the_members_of_a_lost_counter(
    redis: aioredis.Redis, key_prefix: str
) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:reseeded"
    await counter.seed(key, 10, counted=["call-a"])
    assert not await counter.seed(key, 99, counted=["call-b"]), "the counter exists: nothing changes"
    assert await redis.smembers(key + COUNTED_SUFFIX) == {"call-a", SEEDED_MARKER}
    await redis.delete(key)
    assert await counter.seed(key, 20, counted=["call-b"])
    assert await redis.smembers(key + COUNTED_SUFFIX) == {"call-b", SEEDED_MARKER}
    await redis.delete(key)
    assert await counter.seed(key, 0)
    assert await redis.smembers(key + COUNTED_SUFFIX) == {SEEDED_MARKER}


async def test_a_seed_can_count_thousands_of_members(redis: aioredis.Redis, key_prefix: str) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:many"
    members = [f"call-{i}" for i in range(10_000)]
    assert await counter.seed(key, 10_000, counted=members)
    assert await redis.scard(key + COUNTED_SUFFIX) == 10_000 + 1, "and the seed's marker"


async def test_a_counter_whose_counted_set_was_dropped_alone_is_reported_missing(
    redis: aioredis.Redis, key_prefix: str
) -> None:
    """Redis can evict the set but keep the counter: its members must not count twice."""
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:evicted"
    await counter.seed(key, 30, counted=["call-a", "call-b"])
    await redis.delete(key + COUNTED_SUFFIX)
    lost = await counter.reserve(key, 10, 100, require_existing=True, member="call-a")
    assert lost.missing, "call-a is in the seed's 30 already: rebuild rather than add it again"
    assert (lost.admitted, lost.seed_lost) == (False, True)
    assert await redis.exists(key) == 0, "deleted, so the caller can seed it again"
    assert await counter.seed(key, 30, counted=["call-a", "call-b"])
    again = await counter.reserve(key, 10, 100, require_existing=True, member="call-a")
    assert (again.admitted, again.total) == (True, 30)
    plain = f"{key_prefix}:plain"
    assert (await counter.reserve(plain, 5, 100)).total == 5
    assert (await counter.reserve(plain, 5, 100)).total == 10, "a counter that needs no seed has no set"


async def test_the_seeds_marker_cannot_name_a_member(redis: aioredis.Redis, key_prefix: str) -> None:
    counter = CappedCounter(redis, ttl_s=60)
    key = f"{key_prefix}:marker"
    with pytest.raises(ValueError, match="marks a seed"):
        await counter.seed(key, 10, counted=[SEEDED_MARKER])
    await counter.seed(key, 10)
    with pytest.raises(ValueError, match="marks a seed"):
        await counter.reserve(key, 1, 100, require_existing=True, member=SEEDED_MARKER)
    with pytest.raises(ValueError, match="marks a seed"):
        await counter.withdraw(key, SEEDED_MARKER, 1)
    assert await redis.get(key) == "10"
