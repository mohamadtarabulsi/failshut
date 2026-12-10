"""Per-provider daily spend cap: reserve worst case up front, settle to actual after.

Before a call, the gateway reserves the call's worst-case cost (in integer
micro-dollars) with one Lua check-and-increment. If the reservation would push the
provider's counter for the UTC day past its cap, the call is refused. Because the
check and the increment are one atomic step, concurrent callers cannot overshoot.

After the call, the reservation is settled down to the actual cost. On a failure the
provider certainly did not bill for, it is released. On a timeout (the provider may
have billed), it is kept: the counter may over-state spend, never under-state it.

Redis can lose a counter (a restart without persistence, a failover, a flush), and a new
UTC day starts without one. Given the ledger, a missing counter is rebuilt from the day's
ledger rows before anything is reserved against it, so losing Redis does not hand out a
second day's budget. The gateway writes each attempt's ledger row before it reserves, so
the rows can include attempts that have not reserved yet: the rebuilt counter records
which (see :class:`~failclosed.core.redis_atomic.CappedCounter`), and their reservations
then add nothing, so each attempt is counted once however many calls are in flight.
Settling never creates a missing counter; the next reservation rebuilds it. A counter
whose set of counted attempts Redis dropped alone is rebuilt the same way, since its
attempts would otherwise count twice. Without a ledger a lost counter restarts at zero,
which the constructor's docstring states.

An attempt is counted on the UTC day of its ledger row (``at``), even when its reservation
runs a moment after midnight: the counter it reserves on, and the rebuild of that counter,
are the row's day, so each day's counter and ledger cover the same attempts.

If Redis or the ledger cannot be read the call is refused. An unknown provider has no
budget and is refused too.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

import structlog

from failclosed.core.clock import Clock, SystemClock
from failclosed.core.db import DB_ERRORS
from failclosed.core.decimal_money import micros_to_usd, to_non_negative_money, usd_to_micros
from failclosed.core.redis_atomic import CappedCounter, CounterUnavailableError
from failclosed.llm.errors import DailyCapReachedError, DailyCapUnavailableError
from failclosed.llm.ledger import DayPosition

logger = structlog.get_logger(__name__)

MIN_COUNTER_TTL_S = 25 * 3600
"""A daily counter must outlive its day: a shorter TTL would hand out the budget again."""


class DayTotals(Protocol):
    """The durable record a lost counter is rebuilt from (the cost ledger)."""

    async def day_position(self, provider: str, at: datetime) -> DayPosition:
        """Committed spend for ``provider`` on the UTC day containing ``at``, and its attempts in flight."""
        ...


@dataclass(frozen=True)
class Reservation:
    """Micro-dollars held against one provider-day counter."""

    provider: str
    key: str
    micros: int


class DailyCap:
    """Daily spend caps per provider, enforced in Redis."""

    def __init__(
        self,
        counter: CappedCounter,
        *,
        caps_usd: Mapping[str, Decimal],
        key_prefix: str = "failclosed",
        clock: Clock | None = None,
        ledger: DayTotals | None = None,
    ) -> None:
        """Create the cap.

        Args:
            counter: Atomic counter helper; its TTL must be at least 25 hours.
            caps_usd: Daily cap per provider (illustrative, not production).
            key_prefix: Redis key namespace.
            clock: Time source (selects the UTC day).
            ledger: Rebuilds a lost counter from the day's ledger rows. Without one, a
                counter Redis loses restarts at zero for the rest of the day.

        Raises:
            ValueError: The counter's TTL is shorter than a day.
        """
        if counter.ttl_s < MIN_COUNTER_TTL_S:
            raise ValueError(f"daily counter TTL {counter.ttl_s}s is shorter than {MIN_COUNTER_TTL_S}s")
        self._ledger = ledger
        self._counter = counter
        self._caps = {name: usd_to_micros(to_non_negative_money(cap)) for name, cap in caps_usd.items()}
        self._prefix = key_prefix
        self._clock = clock or SystemClock()

    def _day(self, at: datetime | None) -> datetime:
        when = self._clock.now() if at is None else at
        if when.tzinfo is None:
            raise ValueError("a daily cap needs a timezone-aware time to pick its UTC day")
        return when

    def _key(self, provider: str, day: datetime) -> str:
        return f"{self._prefix}:dailycap:{provider}:{day.astimezone(UTC).date().isoformat()}"

    async def reserve(
        self,
        provider: str,
        worst_case_usd: Decimal,
        *,
        attempt: str | None = None,
        at: datetime | None = None,
    ) -> Reservation:
        """Hold ``worst_case_usd`` against the day's counter, or refuse.

        Args:
            provider: Provider name.
            worst_case_usd: Upper bound on the call's cost.
            attempt: The key of the call's own ledger row, already written at this worst
                case (:attr:`~failclosed.llm.ledger.LedgerHold.attempt`). A counter rebuilt
                from rows that include it counts it already, so this reservation adds
                nothing for it. A refusal takes it back out of such a counter; after any
                other failure, release the row and call :meth:`withdraw`.
            at: Picks the UTC day: the time of the attempt's ledger row
                (:attr:`~failclosed.llm.ledger.LedgerHold.occurred_at`), so that an attempt
                written just before midnight is counted on the day its row is. Defaults to now.

        Returns:
            The reservation to settle or release later.

        Raises:
            DailyCapReachedError: The reservation would exceed the cap, or the provider has none.
            DailyCapUnavailableError: The counter (or the ledger it is rebuilt from) could not be read.
            ValueError: ``at`` is naive.
        """
        cap = self._caps.get(provider)
        if cap is None:
            raise DailyCapReachedError(f"no daily cap configured for provider {provider!r}")
        day = self._day(at)
        key = self._key(provider, day)
        micros = usd_to_micros(worst_case_usd)
        rebuild = self._ledger is not None
        try:
            result = await self._counter.reserve(key, micros, cap, require_existing=rebuild, member=attempt)
            if result.missing:
                if result.seed_lost:
                    # Redis dropped the set but kept the counter: rebuilt, its attempts count once.
                    logger.warning("daily_cap.counted_set_lost", provider=provider, key=key)
                await self._rebuild(provider, key, day)
                result = await self._counter.reserve(key, micros, cap, require_existing=True, member=attempt)
        except CounterUnavailableError as exc:
            logger.critical("daily_cap.unavailable_refusing", provider=provider, error=str(exc))
            raise DailyCapUnavailableError(f"daily cap counter for {provider!r} unreadable") from exc
        if result.missing:
            raise DailyCapUnavailableError(f"daily cap counter for {provider!r} vanished while being rebuilt")
        if not result.admitted:
            raise DailyCapReachedError(
                f"{provider} daily cap: spent ${micros_to_usd(result.total)} + "
                f"worst case ${micros_to_usd(micros)} > cap ${micros_to_usd(cap)}"
            )
        return Reservation(provider=provider, key=key, micros=micros)

    async def _rebuild(self, provider: str, key: str, at: datetime) -> None:
        if self._ledger is None:
            raise CounterUnavailableError(f"{key!r} is missing and there is no ledger to rebuild it from")
        try:
            day = await self._ledger.day_position(provider, at)
        except DB_ERRORS as exc:
            logger.critical("daily_cap.rebuild_unreadable_refusing", provider=provider, error=repr(exc))
            raise CounterUnavailableError(f"ledger unreadable while rebuilding {key!r}") from exc
        seed = day.committed_micros
        if await self._counter.seed(key, seed, counted=sorted(day.in_flight)):
            _log_seeded(provider, seed, day)

    async def withdraw(
        self, provider: str, worst_case_usd: Decimal, *, attempt: str, at: datetime | None = None
    ) -> None:
        """Take back an attempt that will never hold a reservation, if a rebuild counted it.

        Call it when :meth:`reserve` raised (or never ran) for an attempt whose ledger row
        was written: a counter rebuilt meanwhile may count that row, and nothing else would
        take it out again. A failure here leaves the counter higher, which only makes the
        cap stricter, so it is logged rather than raised.

        Args:
            provider: Provider name.
            worst_case_usd: The attempt's worst case, as given to :meth:`reserve`.
            attempt: The attempt's key, as given to :meth:`reserve`.
            at: The time given to :meth:`reserve` (it picks the day's counter).
        """
        if provider not in self._caps:
            return
        key = self._key(provider, self._day(at))
        try:
            await self._counter.withdraw(key, attempt, usd_to_micros(worst_case_usd))
        except CounterUnavailableError as exc:
            logger.error("daily_cap.withdraw_failed", provider=provider, error=str(exc))

    async def settle(self, reservation: Reservation, actual_usd: Decimal) -> None:
        """Adjust a reservation to the call's actual cost.

        A failure here leaves the counter at the reserved (higher) figure, which only
        makes the cap stricter, so it is logged rather than raised.

        Args:
            reservation: From :meth:`reserve`.
            actual_usd: What the call actually cost.
        """
        delta = usd_to_micros(actual_usd) - reservation.micros
        await self._adjust(reservation, delta, "daily_cap.settle_failed")

    async def release(self, reservation: Reservation) -> None:
        """Return a whole reservation (the provider did not bill).

        Args:
            reservation: From :meth:`reserve`.
        """
        await self._adjust(reservation, -reservation.micros, "daily_cap.release_failed")

    async def _adjust(self, reservation: Reservation, delta: int, event: str) -> None:
        if delta == 0:
            return
        try:
            # A counter lost mid-call stays lost; the next reservation rebuilds it from the ledger.
            await self._counter.adjust(reservation.key, delta)
        except CounterUnavailableError as exc:
            logger.error(event, provider=reservation.provider, error=str(exc))

    async def spent_usd(self, provider: str) -> Decimal:
        """Today's counted spend for ``provider``.

        Args:
            provider: Provider name.

        Returns:
            Spend in USD.

        Raises:
            DailyCapUnavailableError: The counter could not be read.
        """
        try:
            return micros_to_usd(await self._counter.read(self._key(provider, self._clock.now())))
        except CounterUnavailableError as exc:
            raise DailyCapUnavailableError(str(exc)) from exc


def _log_seeded(provider: str, seed_micros: int, day: DayPosition) -> None:
    """Log a counter seeded from the ledger: routine for a new day, a warning after a loss."""
    if day.settled_rows:
        # Calls settled today, so a counter existed: Redis lost it (flush, restart, failover).
        logger.warning(
            "daily_cap.rebuilt_from_ledger",
            provider=provider,
            spent_usd=str(micros_to_usd(seed_micros)),
            in_flight=len(day.in_flight),
        )
    else:
        # The first calls of the UTC day (or the first ever): nothing was lost. Calls that
        # started at the same moment are already in the ledger, and counted once.
        logger.info(
            "daily_cap.counter_started",
            provider=provider,
            spent_usd=str(micros_to_usd(seed_micros)),
            in_flight=len(day.in_flight),
        )
