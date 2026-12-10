"""Atomic Redis counters: check-and-increment in one Lua script, on integer micro-units.

Any Redis fault raises :class:`CounterUnavailableError`; callers refuse, never assume zero.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import cast

import redis.asyncio as aioredis
from redis.exceptions import RedisError

COUNTED_SUFFIX = ":counted"
"""Suffix for the set of members a seed already counts."""

SEEDED_MARKER = "#seeded"
"""In every seeded counted set; if it is missing, the set was lost."""

# KEYS: counter, counted set. ARGV: amount, cap, ttl, require ('1'), member, marker.
# Returns {1,total} admitted, {0,total} over cap, {-1,0} missing, {-2,0} marker lost.
# A seeded member adds nothing; if refused, its amount comes back out.
_RESERVE_LUA = """
local raw = redis.call('GET', KEYS[1])
local current = 0
if not raw and ARGV[4] == '1' then
  return {-1, 0}
end
if raw then
  current = tonumber(raw)
  if current == nil or current ~= math.floor(current) then
    return redis.error_reply('AGENTFUSE_COUNTER_CORRUPT')
  end
  if ARGV[4] == '1' and redis.call('SISMEMBER', KEYS[2], ARGV[6]) == 0 then
    redis.call('DEL', KEYS[1], KEYS[2])
    return {-2, 0}
  end
end
local amount = tonumber(ARGV[1])
local cap = tonumber(ARGV[2])
if raw and ARGV[5] ~= '' and redis.call('SREM', KEYS[2], ARGV[5]) == 1 then
  if current > cap then
    local total = current - amount
    if total < 0 then
      total = 0
    end
    redis.call('SET', KEYS[1], total, 'KEEPTTL')
    return {0, total}
  end
  return {1, current}
end
if current + amount > cap then
  return {0, current}
end
local total = redis.call('INCRBY', KEYS[1], amount)
if redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
end
return {1, total}
"""

# KEYS: counter, counted set. ARGV: amount, ttl, marker, members...
# Create counter and counted set unless the counter exists. Returns 1 if created.
_SEED_LUA = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  return 0
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
redis.call('DEL', KEYS[2])
for i = 3, #ARGV, 500 do
  redis.call('SADD', KEYS[2], unpack(ARGV, i, math.min(i + 499, #ARGV)))
end
redis.call('EXPIRE', KEYS[2], tonumber(ARGV[2]))
return 1
"""

# KEYS: counter, counted set. ARGV: member, amount.
# Drop a seeded member and its amount, floored at 0. Returns 1 if it was seeded.
_WITHDRAW_LUA = """
if redis.call('SREM', KEYS[2], ARGV[1]) == 0 then
  return 0
end
local raw = redis.call('GET', KEYS[1])
if not raw then
  return 1
end
local current = tonumber(raw)
if current == nil or current ~= math.floor(current) then
  return redis.error_reply('AGENTFUSE_COUNTER_CORRUPT')
end
local total = current - tonumber(ARGV[2])
if total < 0 then
  total = 0
end
redis.call('SET', KEYS[1], total, 'KEEPTTL')
return 1
"""

# Subtract ARGV[1] from KEYS[1], floored at 0. Returns the new total.
_RELEASE_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
  return 0
end
local current = tonumber(raw)
if current == nil then
  return redis.error_reply('AGENTFUSE_COUNTER_CORRUPT')
end
local amount = tonumber(ARGV[1])
local total = current - amount
if total < 0 then
  total = 0
end
redis.call('SET', KEYS[1], total, 'KEEPTTL')
return total
"""

# Add ARGV[1] to KEYS[1] unconditionally; set TTL ARGV[2] if none.
_ADD_LUA = """
local total = redis.call('INCRBY', KEYS[1], tonumber(ARGV[1]))
if redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return total
"""


# Add signed ARGV[1] to an existing KEYS[1], floored at 0. Returns -1 if missing.
_ADJUST_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
  return -1
end
local current = tonumber(raw)
if current == nil or current ~= math.floor(current) then
  return redis.error_reply('AGENTFUSE_COUNTER_CORRUPT')
end
local total = current + tonumber(ARGV[1])
if total < 0 then
  total = 0
end
redis.call('SET', KEYS[1], total, 'KEEPTTL')
return total
"""


class CounterUnavailableError(RuntimeError):
    """The counter could not be read or written. Callers must refuse, not assume zero."""


@dataclass(frozen=True)
class ReserveResult:
    """Outcome of :meth:`CappedCounter.reserve`."""

    admitted: bool
    total: int
    missing: bool = False
    """The key was required but missing; nothing was added."""
    seed_lost: bool = False
    """The key had lost its seed's counted set, so it was deleted."""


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
        self._adjust = redis.register_script(_ADJUST_LUA)
        self._seed = redis.register_script(_SEED_LUA)
        self._withdraw = redis.register_script(_WITHDRAW_LUA)

    @property
    def ttl_s(self) -> int:
        """Expiry applied to a counter key the first time it is written."""
        return self._ttl_s

    async def reserve(
        self, key: str, amount: int, cap: int, *, require_existing: bool = False, member: str | None = None
    ) -> ReserveResult:
        """Add ``amount`` to ``key`` only if the total stays at or below ``cap``.

        Args:
            key: Counter key.
            amount: Units to add; must be >= 0.
            cap: Inclusive ceiling; must be >= 0.
            require_existing: Report a missing key instead of treating it as zero.
            member: Names this reservation; a member the seed already counted adds nothing.

        Returns:
            Whether the reservation was admitted, and the resulting (or current) total.

        Raises:
            CounterUnavailableError: On any Redis failure or a corrupt counter value.
        """
        _check_units(amount, cap)
        _check_member(member or "")
        try:
            raw = await self._reserve(
                keys=[key, key + COUNTED_SUFFIX],
                args=[
                    amount,
                    cap,
                    self._ttl_s,
                    "1" if require_existing else "0",
                    member or "",
                    SEEDED_MARKER,
                ],
            )
        except RedisError as exc:
            raise CounterUnavailableError(f"reserve on {key!r} failed: {exc}") from exc
        admitted, total = (int(v) for v in cast(list[int], raw))
        if admitted < 0:
            return ReserveResult(admitted=False, total=0, missing=True, seed_lost=admitted == -2)
        return ReserveResult(admitted=bool(admitted), total=total)

    async def seed(self, key: str, amount: int, *, counted: Iterable[str] = ()) -> bool:
        """Create ``key`` at ``amount`` with the TTL, unless it already exists.

        Args:
            key: Counter key.
            amount: Starting units; must be >= 0.
            counted: Members ``amount`` already includes; their :meth:`reserve` adds nothing.

        Returns:
            ``True`` if this call created the key; ``False`` if another writer got there first.

        Raises:
            CounterUnavailableError: On any Redis failure.
            ValueError: A member is :data:`SEEDED_MARKER`.
        """
        _check_units(amount, 0)
        members = list(counted)
        for member in members:
            _check_member(member)
        try:
            created = await self._seed(
                keys=[key, key + COUNTED_SUFFIX], args=[amount, self._ttl_s, SEEDED_MARKER, *members]
            )
        except RedisError as exc:
            raise CounterUnavailableError(f"seed of {key!r} failed: {exc}") from exc
        return bool(created)

    async def withdraw(self, key: str, member: str, amount: int) -> bool:
        """Take a member that will never reserve out of the seed of ``key``.

        Args:
            key: Counter key.
            member: The member, as given to :meth:`seed`.
            amount: The member's units; must be >= 0.

        Returns:
            ``True`` if the seed had counted the member.

        Raises:
            CounterUnavailableError: On any Redis failure or a corrupt counter value.
        """
        _check_units(amount, 0)
        _check_member(member)
        try:
            return bool(await self._withdraw(keys=[key, key + COUNTED_SUFFIX], args=[member, amount]))
        except RedisError as exc:
            raise CounterUnavailableError(f"withdraw from {key!r} failed: {exc}") from exc

    async def adjust(self, key: str, delta: int) -> int | None:
        """Add a signed ``delta`` to an existing key, flooring at zero; never create the key.

        A missing key stays missing, so :meth:`reserve` rebuilds it from the durable record.

        Args:
            key: Counter key.
            delta: Units to add (negative to subtract).

        Returns:
            The new total, or ``None`` if the key does not exist.

        Raises:
            CounterUnavailableError: On any Redis failure or a corrupt counter value.
        """
        if isinstance(delta, bool):
            raise TypeError("counter units must be int, not bool")
        try:
            total = int(cast(int, await self._adjust(keys=[key], args=[delta])))
        except RedisError as exc:
            raise CounterUnavailableError(f"adjust on {key!r} failed: {exc}") from exc
        return None if total < 0 else total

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


def _check_member(member: str) -> None:
    if member == SEEDED_MARKER:
        raise ValueError(f"{SEEDED_MARKER!r} marks a seed; it cannot name a member")
