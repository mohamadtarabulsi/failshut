"""Atomic Redis counters: check-and-increment in one Lua script, on integer micro-units.

``reserve`` adds ``amount`` only if the counter would stay at or below ``cap``. Because
the read, compare and write happen inside one script, N concurrent callers can never
push the counter past the cap, which a read-then-write pair cannot promise.

A counter rebuilt from a durable record (:meth:`CappedCounter.seed`) can already count
work whose own reservation has not happened yet. The seed names that work (its
*members*), in a companion set beside the counter (the counter's key plus
:data:`COUNTED_SUFFIX`). A reservation that names a member it finds there adds nothing,
because the seed counts it already; so the rebuilt counter counts everything once.

The two keys are meant to live and die together, but Redis can drop one of them alone (an
eviction policy picks keys one at a time). A lost counter is rebuilt. A lost set would
make its members count twice, so every seed also adds :data:`SEEDED_MARKER`, which no
reservation takes out: a reservation that requires the counter and finds it without its
marker deletes the counter and reports it missing, so the caller rebuilds both.

Any Redis fault (connection, timeout, a non-integer value in the key) surfaces as
:class:`CounterUnavailableError`. Callers treat that as a refusal, never as zero.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import cast

import redis.asyncio as aioredis
from redis.exceptions import RedisError

COUNTED_SUFFIX = ":counted"
"""Appended to a counter's key to name the set of members its seed already counts."""

SEEDED_MARKER = "#seeded"
"""Every seed puts this in its counted set and nothing takes it out: a seeded counter whose
set lacks it has lost the set. It cannot be a member."""

# KEYS[1]=counter  KEYS[2]=its counted set  ARGV[1]=amount  ARGV[2]=cap  ARGV[3]=ttl seconds
# ARGV[4]='1' to require the key  ARGV[5]=member ('' for none)  ARGV[6]=the seed's marker
# Returns {1, new_total} when admitted, {0, current_total} when it would exceed the cap, and
# {-1, 0} when the key is missing and ARGV[4] asks for it to exist (the caller seeds it first).
# A required key whose set has lost the marker is deleted and reported as {-2, 0}: its seed's
# members would otherwise count twice, so the caller rebuilds it as if it were missing.
# A member the seed already counted adds nothing when admitted; when refused, its amount
# comes back out of the counter, since the seed added it. Either way it leaves the set.
# A non-integer value makes tonumber() return nil and the script raise: unreadable, not zero.
_RESERVE_LUA = """
local raw = redis.call('GET', KEYS[1])
local current = 0
if not raw and ARGV[4] == '1' then
  return {-1, 0}
end
if raw then
  current = tonumber(raw)
  if current == nil or current ~= math.floor(current) then
    return redis.error_reply('FAILCLOSED_COUNTER_CORRUPT')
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

# KEYS[1]=counter  KEYS[2]=its counted set  ARGV[1]=amount  ARGV[2]=ttl seconds
# ARGV[3]=the seed's marker  ARGV[4..]=members
# Creates the counter at ARGV[1] and replaces the counted set (the marker and the members, with
# the counter's TTL), unless the counter exists.
# Returns 1 when this call created it, 0 when another writer got there first.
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

# KEYS[1]=counter  KEYS[2]=its counted set  ARGV[1]=member  ARGV[2]=amount
# Takes a member that will never reserve out of the set, and its amount out of the counter
# (floored at zero, keeping the TTL). Returns 1 if the seed had counted it, else 0.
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
  return redis.error_reply('FAILCLOSED_COUNTER_CORRUPT')
end
local total = current - tonumber(ARGV[2])
if total < 0 then
  total = 0
end
redis.call('SET', KEYS[1], total, 'KEEPTTL')
return 1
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


# KEYS[1]=counter  ARGV[1]=signed delta. Applies only to an existing key, floored at zero,
# keeping its TTL. Returns the new total, or -1 when the key is missing (nothing is created).
_ADJUST_LUA = """
local raw = redis.call('GET', KEYS[1])
if not raw then
  return -1
end
local current = tonumber(raw)
if current == nil or current ~= math.floor(current) then
  return redis.error_reply('FAILCLOSED_COUNTER_CORRUPT')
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
    """The key did not exist and the caller required it to (nothing was added)."""
    seed_lost: bool = False
    """The key existed without its seed's counted set, so it was deleted (``missing`` too)."""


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
            require_existing: Report a missing key (``missing=True``) instead of treating it as
                zero, so the caller can rebuild it from a durable record with :meth:`seed`.
                Only :meth:`seed` may create such a key: one found without its seed's counted
                set is deleted and reported missing too (``seed_lost=True``).
            member: Names this reservation. If the seed of ``key`` counted it already, nothing
                is added: it is admitted while the total is at or below ``cap``, and when
                refused its ``amount`` is taken back out.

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

        Its counted set is replaced by ``counted`` and :data:`SEEDED_MARKER`, with the same TTL.

        Args:
            key: Counter key.
            amount: Starting units; must be >= 0.
            counted: Members whose amounts ``amount`` already includes although they have not
                reserved yet; their own :meth:`reserve` then adds nothing.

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

        Its ``amount`` comes off the counter (floored at zero) if the seed had counted it;
        otherwise nothing changes.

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

        A missing key is left missing, so the next :meth:`reserve` with
        ``require_existing`` rebuilds it from the durable record instead of starting
        from a partial figure.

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
