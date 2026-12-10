"""Atomic Redis counters: check-and-increment in one Lua script, on integer micro-units.

``reserve`` adds ``amount`` only if the counter would stay at or below ``cap``. Because
the read, compare and write happen inside one script, N concurrent callers can never
push the counter past the cap, which a read-then-write pair cannot promise.

Any Redis fault (connection, timeout, a non-integer value in the key) surfaces as
:class:`CounterUnavailableError`. Callers treat that as a refusal, never as zero.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

import redis.asyncio as aioredis
from redis.exceptions import RedisError

# KEYS[1]=counter  ARGV[1]=amount  ARGV[2]=cap  ARGV[3]=ttl seconds
# Returns {1, new_total} when admitted, {0, current_total} when it would exceed the cap.
# A non-integer value makes tonumber() return nil and the script raise: unreadable, not zero.
_RESERVE_LUA = """
local raw = redis.call('GET', KEYS[1])
local current = 0
if raw then
  current = tonumber(raw)
  if current == nil or current ~= math.floor(current) then
    return redis.error_reply('FAILCLOSED_COUNTER_CORRUPT')
  end
end
local amount = tonumber(ARGV[1])
local cap = tonumber(ARGV[2])
if current + amount > cap then
  return {0, current}
end
local total = redis.call('INCRBY', KEYS[1], amount)
if redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
end
return {1, total}
"""

# KEYS[1]=counter  ARGV[1]=amount. Decrement, floored at zero. Returns the new total.
_RELEASE_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
  return 0
end
local current = tonumber(raw)
if current == nil then
  return redis.error_reply('FAILCLOSED_COUNTER_CORRUPT')
end
local amount = tonumber(ARGV[1])
local total = current - amount
if total < 0 then
  total = 0
end
redis.call('SET', KEYS[1], total, 'KEEPTTL')
return total
"""

# KEYS[1]=counter  ARGV[1]=amount  ARGV[2]=ttl seconds. Unconditional add (spend already happened).
_ADD_LUA = """
local total = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
if redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return total
"""


class CounterUnavailableError(RuntimeError):
    """The counter could not be read or written. Callers must refuse, not assume zero."""


@dataclass(frozen=True)
class ReserveResult:
    """Outcome of :meth:`CappedCounter.reserve`."""

    admitted: bool
    total: int


class CappedCounter:
    """Integer counters with atomic capped reservation."""

    def __init__(self, redis: aioredis.Redis, *, ttl_s: int) -> None:
        """Create the counter helper.

        Args:
            redis: An asyncio Redis client configured with socket timeouts.
            ttl_s: Expiry applied to a counter key the first time it is written.
        """
        if ttl_s <= 0:
            raise ValueError("ttl_s must be positive")
        self._redis = redis
        self._ttl_s = ttl_s
        self._reserve = redis.register_script(_RESERVE_LUA)
        self._release = redis.register_script(_RELEASE_LUA)
        self._add = redis.register_script(_ADD_LUA)

    async def reserve(self, key: str, amount: int, cap: int) -> ReserveResult:
        """Add ``amount`` to ``key`` only if the total stays at or below ``cap``.

        Args:
            key: Counter key.
            amount: Units to add; must be >= 0.
            cap: Inclusive ceiling; must be >= 0.

        Returns:
            Whether the reservation was admitted, and the resulting (or current) total.

        Raises:
            CounterUnavailableError: On any Redis failure or a corrupt counter value.
        """
        _check_units(amount, cap)
        try:
            raw = await self._reserve(keys=[key], args=[amount, cap, self._ttl_s])
        except RedisError as exc:
            raise CounterUnavailableError(f"reserve on {key!r} failed: {exc}") from exc
        admitted, total = cast(list[int], raw)
        return ReserveResult(admitted=bool(admitted), total=int(total))

    async def release(self, key: str, amount: int) -> int:
        """Subtract ``amount`` from ``key``, flooring at zero.

        Args:
            key: Counter key.
            amount: Units to subtract; must be >= 0.

        Returns:
            The new total.

        Raises:
            CounterUnavailableError: On any Redis failure or a corrupt counter value.
        """
        _check_units(amount, 0)
        try:
            return int(cast(int, await self._release(keys=[key], args=[amount])))
        except RedisError as exc:
            raise CounterUnavailableError(f"release on {key!r} failed: {exc}") from exc

    async def add(self, key: str, amount: int) -> int:
        """Add ``amount`` unconditionally (used to record spend that already happened).

        Args:
            key: Counter key.
            amount: Units to add; must be >= 0.

        Returns:
            The new total.

        Raises:
            CounterUnavailableError: On any Redis failure.
        """
        _check_units(amount, 0)
        try:
            return int(cast(int, await self._add(keys=[key], args=[amount, self._ttl_s])))
        except RedisError as exc:
            raise CounterUnavailableError(f"add on {key!r} failed: {exc}") from exc

    async def read(self, key: str) -> int:
        """Read a counter; a missing key is zero, a non-integer value is an error.

        Args:
            key: Counter key.

        Returns:
            The current total.

        Raises:
            CounterUnavailableError: On any Redis failure or a non-integer value.
        """
        try:
            raw = await self._redis.get(key)
        except RedisError as exc:
            raise CounterUnavailableError(f"read of {key!r} failed: {exc}") from exc
        if raw is None:
            return 0
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        if not text.isdigit():
            raise CounterUnavailableError(f"counter {key!r} holds a non-integer value")
        return int(text)


def _check_units(amount: int, cap: int) -> None:
    if isinstance(amount, bool) or isinstance(cap, bool):
        raise TypeError("counter units must be int, not bool")
    if amount < 0 or cap < 0:
        raise ValueError("counter units must be >= 0")
