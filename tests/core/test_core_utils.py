"""Backoff, atomic writes and rate limiting."""

import os
import random
from datetime import UTC, datetime
from pathlib import Path

import pytest

from failclosed.core.backoff import backoff_delay, full_jitter, parse_retry_after, retry_async
from failclosed.core.clock import ManualClock
from failclosed.core.io_atomic import atomic_write_bytes, atomic_write_text
from failclosed.core.rate_limit import KeyedRateLimiter, TokenBucket


def test_backoff_grows_and_is_capped() -> None:
    delays = [backoff_delay(n, base_s=0.5, cap_s=4.0) for n in range(6)]
    assert delays == [0.5, 1.0, 2.0, 4.0, 4.0, 4.0]
    rng = random.Random(7)
    assert all(0.0 <= full_jitter(d, rng) <= d for d in delays)


def test_retry_after_parses_seconds_and_dates_and_clamps() -> None:
    now = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
    assert parse_retry_after("3", now=now, cap_s=10) == 3.0
    assert parse_retry_after("3600", now=now, cap_s=10) == 10.0
    assert parse_retry_after("Thu, 15 Jan 2026 12:00:05 GMT", now=now, cap_s=10) == 5.0
    assert parse_retry_after("soon", now=now, cap_s=10) is None
    assert parse_retry_after(None, now=now, cap_s=10) is None


async def test_retry_only_retries_listed_errors() -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    calls = 0

    async def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise ConnectionError("transient")
        return "ok"

    assert (
        await retry_async(
            flaky, attempts=3, retry_on=(ConnectionError,), base_s=0.1, cap_s=1, sleep=fake_sleep
        )
        == "ok"
    )
    assert len(sleeps) == 2

    async def broken() -> str:
        raise ValueError("not transient")

    with pytest.raises(ValueError, match="not transient"):
        await retry_async(
            broken, attempts=5, retry_on=(ConnectionError,), base_s=0.1, cap_s=1, sleep=fake_sleep
        )
    assert len(sleeps) == 2


def test_atomic_write_replaces_whole_file(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    atomic_write_text(target, '{"v": 1}')
    atomic_write_bytes(target, b'{"v": 2}')
    assert target.read_bytes() == b'{"v": 2}'
    assert os.listdir(tmp_path) == ["state.json"]


def test_atomic_write_failure_leaves_the_original(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    target.write_text("original")
    with pytest.raises(TypeError):
        atomic_write_bytes(target, "not bytes")  # type: ignore[arg-type]
    assert target.read_text() == "original"
    assert os.listdir(tmp_path) == ["state.json"]


def test_token_bucket_refills_with_time() -> None:
    clock = ManualClock()
    bucket = TokenBucket(capacity=2, refill_per_s=1, clock=clock)
    assert bucket.try_acquire()
    assert bucket.try_acquire()
    assert not bucket.try_acquire()
    clock.advance(1.0)
    assert bucket.try_acquire()


def test_keyed_limiter_refuses_new_keys_when_full_instead_of_evicting() -> None:
    limiter = KeyedRateLimiter(capacity=1, refill_per_s=0.001, max_keys=2, clock=ManualClock())
    assert limiter.try_acquire("tenant-a")
    assert limiter.try_acquire("tenant-b")
    assert not limiter.try_acquire("tenant-c")
    assert not limiter.try_acquire("tenant-a")
