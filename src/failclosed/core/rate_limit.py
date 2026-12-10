"""Token-bucket rate limiting, per key, with a bounded key registry.

The registry refuses a new key once it is full instead of evicting an old one:
evicting would hand the evicted caller a fresh, full bucket, which is a fail-open.
"""

from __future__ import annotations

from failclosed.core.clock import Clock, SystemClock


class TokenBucket:
    """A classic token bucket on a monotonic clock."""

    def __init__(self, *, capacity: float, refill_per_s: float, clock: Clock | None = None) -> None:
        """Create a full bucket.

        Args:
            capacity: Maximum tokens (the burst size).
            refill_per_s: Tokens added per second.
            clock: Time source.
        """
        if capacity <= 0 or refill_per_s <= 0:
            raise ValueError("capacity and refill_per_s must be positive")
        self._capacity = capacity
        self._refill = refill_per_s
        self._clock = clock or SystemClock()
        self._tokens = capacity
        self._stamp = self._clock.monotonic()

    def _top_up(self) -> None:
        now = self._clock.monotonic()
        elapsed = max(0.0, now - self._stamp)
        self._tokens = min(self._capacity, self._tokens + elapsed * self._refill)
        self._stamp = now

    @property
    def available(self) -> float:
        """Tokens available right now."""
        self._top_up()
        return self._tokens

    def try_acquire(self, cost: float = 1.0) -> bool:
        """Take ``cost`` tokens if available.

        Args:
            cost: Tokens to take; must be positive and at most the capacity.

        Returns:
            ``True`` if the tokens were taken, ``False`` if the caller must be refused.
        """
        if cost <= 0 or cost > self._capacity:
            raise ValueError("cost must be in (0, capacity]")
        self._top_up()
        if self._tokens >= cost:
            self._tokens -= cost
            return True
        return False


class KeyedRateLimiter:
    """One bucket per key (e.g. per tenant), with a hard limit on distinct keys."""

    def __init__(
        self, *, capacity: float, refill_per_s: float, max_keys: int, clock: Clock | None = None
    ) -> None:
        """Create the limiter.

        Args:
            capacity: Burst size per key.
            refill_per_s: Refill rate per key.
            max_keys: Distinct keys tracked before new keys are refused.
            clock: Time source.
        """
        if max_keys <= 0:
            raise ValueError("max_keys must be positive")
        self._capacity = capacity
        self._refill = refill_per_s
        self._max_keys = max_keys
        self._clock = clock or SystemClock()
        self._buckets: dict[str, TokenBucket] = {}

    def try_acquire(self, key: str, cost: float = 1.0) -> bool:
        """Take tokens from ``key``'s bucket.

        Args:
            key: The caller key.
            cost: Tokens to take.

        Returns:
            ``False`` if the bucket is empty or the registry is full for a new key.
        """
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self._max_keys:
                return False
            bucket = TokenBucket(capacity=self._capacity, refill_per_s=self._refill, clock=self._clock)
            self._buckets[key] = bucket
        return bucket.try_acquire(cost)
