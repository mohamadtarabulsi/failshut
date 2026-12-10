"""Per-provider daily spend cap: reserve worst case up front, settle to actual after.

A lost counter is rebuilt from the day's ledger rows; any read failure refuses.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

import structlog

from agentfuse.core.clock import Clock, SystemClock
from agentfuse.core.db import DB_ERRORS
from agentfuse.core.decimal_money import micros_to_usd, to_non_negative_money, usd_to_micros
from agentfuse.core.redis_atomic import CappedCounter, CounterUnavailableError
from agentfuse.llm.errors import DailyCapReachedError, DailyCapUnavailableError
from agentfuse.llm.ledger import DayPosition

logger = structlog.get_logger(__name__)

MIN_COUNTER_TTL_S = 25 * 3600
"""A counter must outlive its day, or the budget is handed out twice."""


class DayTotals(Protocol):
    """The durable record a lost counter is rebuilt from (the cost ledger)."""

    async def day_position(self, provider: str, at: datetime) -> DayPosition:
        """Committed spend for ``provider`` on the UTC day of ``at``, plus attempts in flight."""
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
        key_prefix: str = "agentfuse",
        clock: Clock | None = None,
        ledger: DayTotals | None = None,
    ) -> None:
        """Create the cap.

        Args:
            counter: Atomic counter helper; its TTL must be at least 25 hours.
            caps_usd: Daily cap per provider (illustrative, not production).
            key_prefix: Redis key namespace.
            clock: Time source (selects the UTC day).
            ledger: Rebuilds a lost counter; without it a lost counter restarts at zero.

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
            attempt: Key of the call's ledger row, so a rebuilt counter counts it once.
            at: Time of the attempt's ledger row; picks the UTC day. Defaults to now.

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
                    # Set lost, counter kept: rebuild so attempts count once.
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

        Failures are logged, not raised: a higher counter only makes the cap stricter.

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

        Failures are logged, not raised: a higher counter only makes the cap stricter.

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
            # A lost counter stays lost; the next reserve rebuilds it.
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
        # Calls settled today, so Redis lost the counter.
        logger.warning(
            "daily_cap.rebuilt_from_ledger",
            provider=provider,
            spent_usd=str(micros_to_usd(seed_micros)),
            in_flight=len(day.in_flight),
        )
    else:
        # First calls of the UTC day: nothing was lost.
        logger.info(
            "daily_cap.counter_started",
            provider=provider,
            spent_usd=str(micros_to_usd(seed_micros)),
            in_flight=len(day.in_flight),
        )
