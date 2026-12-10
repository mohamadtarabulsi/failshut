"""Capped exponential backoff with full jitter, and a bounded async retry helper.

Retries are opt-in per exception type: an exception that is not listed propagates
on the first attempt, so a programming error is never retried into a bill.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime


def backoff_delay(attempt: int, *, base_s: float, cap_s: float, factor: float = 2.0) -> float:
    """Return the un-jittered delay before retry number ``attempt``.

    Args:
        attempt: Zero-based retry number.
        base_s: Delay before the first retry.
        cap_s: Upper bound on any delay.
        factor: Growth factor per attempt.

    Returns:
        ``min(cap_s, base_s * factor**attempt)``.
    """
    if attempt < 0 or base_s < 0 or cap_s < 0 or factor < 1:
        raise ValueError("attempt, base_s and cap_s must be >= 0 and factor >= 1")
    # Compare in log space would be overkill; cap the exponent to keep the float finite.
    exponent = min(attempt, 64)
    return float(min(cap_s, base_s * factor**exponent))


def full_jitter(delay_s: float, rng: random.Random) -> float:
    """Return a uniformly random delay in ``[0, delay_s]`` ("full jitter").

    Args:
        delay_s: The un-jittered delay.
        rng: Random source; inject a seeded one in tests.

    Returns:
        The jittered delay.
    """
    return rng.uniform(0.0, max(0.0, delay_s))


def parse_retry_after(value: str | None, *, now: datetime, cap_s: float) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or HTTP-date).

    Args:
        value: Raw header value, or ``None``.
        now: Current time, timezone-aware.
        cap_s: Largest delay to honour; larger values are clamped.

    Returns:
        Seconds to wait, clamped to ``[0, cap_s]``, or ``None`` if absent or unparseable.
    """
    if value is None or not value.strip():
        return None
    text = value.strip()
    if text.isdigit():
        return min(float(text), cap_s)
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return min(max(0.0, (when - now).total_seconds()), cap_s)


async def retry_async[T](
    fn: Callable[[], Awaitable[T]],
    *,
    attempts: int,
    retry_on: tuple[type[Exception], ...],
    base_s: float,
    cap_s: float,
    rng: random.Random | None = None,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """Call ``fn`` up to ``attempts`` times, sleeping with jitter between listed failures.

    Args:
        fn: The coroutine factory to call.
        attempts: Total attempts, at least 1.
        retry_on: Exception types that may be retried. Anything else propagates at once.
        base_s: Base delay for :func:`backoff_delay`.
        cap_s: Delay cap for :func:`backoff_delay`.
        rng: Random source for jitter.
        sleep: Sleep function; injected in tests.

    Returns:
        Whatever ``fn`` returns on its first success.

    Raises:
        Exception: The last listed exception once attempts are exhausted, or any
            unlisted exception immediately.
    """
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    source = rng or random.Random()  # noqa: S311 - jitter, not cryptography
    for attempt in range(attempts):
        try:
            return await fn()
        except retry_on:
            if attempt == attempts - 1:
                raise
        await sleep(full_jitter(backoff_delay(attempt, base_s=base_s, cap_s=cap_s), source))
    raise AssertionError("unreachable")  # pragma: no cover
