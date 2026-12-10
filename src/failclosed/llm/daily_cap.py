"""Per-provider daily spend cap: reserve worst case up front, settle to actual after.

Before a call, the gateway reserves the call's worst-case cost (in integer
micro-dollars) with one Lua check-and-increment. If the reservation would push the
provider's counter for the UTC day past its cap, the call is refused. Because the
check and the increment are one atomic step, concurrent callers cannot overshoot.

After the call, the reservation is settled down to the actual cost. On a failure the
provider certainly did not bill for, it is released. On a timeout (the provider may
have billed), it is kept: the counter may over-state spend, never under-state it.

If Redis cannot be read the call is refused. An unknown provider has no budget and is
refused too.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

import structlog

from failclosed.core.clock import Clock, SystemClock
from failclosed.core.decimal_money import micros_to_usd, to_non_negative_money, usd_to_micros
from failclosed.core.redis_atomic import CappedCounter, CounterUnavailableError
from failclosed.llm.errors import DailyCapReachedError, DailyCapUnavailableError

logger = structlog.get_logger(__name__)

_KEY_TTL_S = 2 * 24 * 3600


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
    ) -> None:
        """Create the cap.

        Args:
            counter: Atomic counter helper.
            caps_usd: Daily cap per provider (illustrative, not production).
            key_prefix: Redis key namespace.
            clock: Time source (selects the UTC day).
        """
        self._counter = counter
        self._caps = {name: usd_to_micros(to_non_negative_money(cap)) for name, cap in caps_usd.items()}
        self._prefix = key_prefix
        self._clock = clock or SystemClock()

    def _key(self, provider: str) -> str:
        day = self._clock.now().date().isoformat()
        return f"{self._prefix}:dailycap:{provider}:{day}"

    async def reserve(self, provider: str, worst_case_usd: Decimal) -> Reservation:
        """Hold ``worst_case_usd`` against today's counter, or refuse.

        Args:
            provider: Provider name.
            worst_case_usd: Upper bound on the call's cost.

        Returns:
            The reservation to settle or release later.

        Raises:
            DailyCapReachedError: The reservation would exceed the cap, or the provider has none.
            DailyCapUnavailableError: The counter could not be read.
        """
        cap = self._caps.get(provider)
        if cap is None:
            raise DailyCapReachedError(f"no daily cap configured for provider {provider!r}")
        key = self._key(provider)
        micros = usd_to_micros(worst_case_usd)
        try:
            result = await self._counter.reserve(key, micros, cap)
        except CounterUnavailableError as exc:
            logger.critical("daily_cap.unavailable_refusing", provider=provider, error=str(exc))
            raise DailyCapUnavailableError(f"daily cap counter for {provider!r} unreadable") from exc
        if not result.admitted:
            raise DailyCapReachedError(
                f"{provider} daily cap: spent ${micros_to_usd(result.total)} + "
                f"worst case ${micros_to_usd(micros)} > cap ${micros_to_usd(cap)}"
            )
        return Reservation(provider=provider, key=key, micros=micros)

    async def settle(self, reservation: Reservation, actual_usd: Decimal) -> None:
        """Adjust a reservation to the call's actual cost.

        A failure here leaves the counter at the reserved (higher) figure, which only
        makes the cap stricter, so it is logged rather than raised.

        Args:
            reservation: From :meth:`reserve`.
            actual_usd: What the call actually cost.
        """
        actual = usd_to_micros(actual_usd)
        delta = actual - reservation.micros
        try:
            if delta < 0:
                await self._counter.release(reservation.key, -delta)
            elif delta > 0:
                await self._counter.add(reservation.key, delta)
        except CounterUnavailableError as exc:
            logger.error("daily_cap.settle_failed", provider=reservation.provider, error=str(exc))

    async def release(self, reservation: Reservation) -> None:
        """Return a whole reservation (the provider did not bill).

        Args:
            reservation: From :meth:`reserve`.
        """
        try:
            await self._counter.release(reservation.key, reservation.micros)
        except CounterUnavailableError as exc:
            logger.error("daily_cap.release_failed", provider=reservation.provider, error=str(exc))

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
            return micros_to_usd(await self._counter.read(self._key(provider)))
        except CounterUnavailableError as exc:
            raise DailyCapUnavailableError(str(exc)) from exc
