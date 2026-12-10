"""A circuit breaker per model: sliding-window failure count, single half-open probe.

Semantics:

* CLOSED: calls pass. Each failure is timestamped; failures older than ``window_s``
  expire. When ``failure_threshold`` failures sit inside the window, the breaker OPENS.
  A success does not reset the count, so a flapping upstream (fail, ok, fail, ok, ...)
  still trips it. A consecutive-failure counter never would.
* OPEN: calls are refused at once, with no network I/O.
* After ``cooldown_s`` the next caller becomes the single HALF_OPEN probe. While the
  probe is in flight every other caller is refused fast. Probe success closes the
  breaker; probe failure re-opens it with a fresh cooldown.
* Exceptions listed in ``ignored_exceptions`` count as neither success nor failure (a
  malformed request says nothing about upstream health). An ignored or cancelled probe
  releases the probe slot and leaves the breaker HALF_OPEN for the next caller.

State changes go to a non-blocking :class:`TransitionSink`. The breaker never awaits it.

The permit methods are synchronous: asyncio switches tasks only at ``await``, so the
check-and-claim of the probe slot is atomic without a lock.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

import structlog

from failclosed.core.clock import Clock, SystemClock
from failclosed.llm.errors import BreakerOpenError

logger = structlog.get_logger(__name__)


class BreakerState(StrEnum):
    """Breaker states, as stored in ``breaker_transitions``."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class TransitionEvent:
    """One state change, for telemetry and the ``breaker_transitions`` table."""

    breaker_key: str
    from_state: BreakerState
    to_state: BreakerState
    reason: str
    failures_in_window: int
    occurred_at: datetime


class TransitionSink(Protocol):
    """Receives transitions. ``emit`` must return immediately and never raise."""

    def emit(self, event: TransitionEvent) -> None:
        """Accept (or drop) one event without blocking."""
        ...


class NullSink:
    """Discards transitions."""

    def emit(self, event: TransitionEvent) -> None:
        """Discard the event."""


@dataclass(frozen=True)
class BreakerConfig:
    """Breaker tuning. Defaults are illustrative, not production."""

    failure_threshold: int = 5
    window_s: float = 60.0
    cooldown_s: float = 30.0
    ignored_exceptions: tuple[type[BaseException], ...] = ()

    def __post_init__(self) -> None:
        """Validate the configuration."""
        if self.failure_threshold <= 0:
            raise ValueError("failure_threshold must be positive")
        if self.window_s <= 0 or self.cooldown_s <= 0:
            raise ValueError("window_s and cooldown_s must be positive")


@dataclass(frozen=True)
class Permit:
    """Permission to make one call. ``probe`` marks the single half-open probe."""

    breaker_key: str
    probe: bool


@dataclass
class _Bucket:
    state: BreakerState = BreakerState.CLOSED
    failures: deque[float] = field(default_factory=deque)
    opened_at: float = 0.0
    probe_in_flight: bool = False


class CircuitBreaker:
    """Breaker for one key (one model)."""

    def __init__(
        self,
        key: str,
        config: BreakerConfig,
        *,
        clock: Clock | None = None,
        sink: TransitionSink | None = None,
    ) -> None:
        """Create a closed breaker.

        Args:
            key: Breaker key, normally the model name.
            config: Thresholds and ignored exception types.
            clock: Time source (monotonic for windows, wall for events).
            sink: Where transitions go.
        """
        self._key = key
        self._config = config
        self._clock = clock or SystemClock()
        self._sink = sink or NullSink()
        self._bucket = _Bucket()

    @property
    def key(self) -> str:
        """The breaker key."""
        return self._key

    @property
    def state(self) -> BreakerState:
        """Current state, without side effects."""
        return self._bucket.state

    @property
    def failures_in_window(self) -> int:
        """Failures currently inside the window."""
        self._prune(self._clock.monotonic())
        return len(self._bucket.failures)

    def acquire(self) -> Permit:
        """Ask to make one call.

        Returns:
            A permit to pass back to :meth:`record_success`, :meth:`record_failure`
            or :meth:`release`.

        Raises:
            BreakerOpenError: The breaker is open, or a half-open probe is in flight.
        """
        bucket = self._bucket
        if bucket.state is BreakerState.CLOSED:
            return Permit(self._key, probe=False)
        now = self._clock.monotonic()
        if bucket.state is BreakerState.OPEN:
            if now - bucket.opened_at < self._config.cooldown_s:
                raise BreakerOpenError(self._key)
            self._transition(BreakerState.HALF_OPEN, "cooldown_elapsed")
        if bucket.probe_in_flight:
            raise BreakerOpenError(self._key)
        bucket.probe_in_flight = True
        return Permit(self._key, probe=True)

    def record_success(self, permit: Permit) -> None:
        """Report a successful call.

        Args:
            permit: The permit from :meth:`acquire`.
        """
        if permit.probe:
            self._bucket.probe_in_flight = False
            self._bucket.failures.clear()
            self._transition(BreakerState.CLOSED, "probe_succeeded")

    def record_failure(self, permit: Permit, exc: BaseException) -> None:
        """Report a failed call. Ignored exception types count as neither outcome.

        Args:
            permit: The permit from :meth:`acquire`.
            exc: What the call raised.
        """
        if isinstance(exc, self._config.ignored_exceptions):
            self.release(permit)
            return
        bucket = self._bucket
        now = self._clock.monotonic()
        bucket.failures.append(now)
        self._prune(now)
        if permit.probe:
            bucket.probe_in_flight = False
            bucket.opened_at = now
            self._transition(BreakerState.OPEN, "probe_failed")
        elif bucket.state is BreakerState.CLOSED and len(bucket.failures) >= self._config.failure_threshold:
            bucket.opened_at = now
            self._transition(BreakerState.OPEN, "threshold_reached")

    def release(self, permit: Permit) -> None:
        """Give a permit back without an outcome (refused downstream, cancelled, ignored).

        Args:
            permit: The permit from :meth:`acquire`.
        """
        if permit.probe:
            self._bucket.probe_in_flight = False

    async def call[T](self, fn: Callable[[], Awaitable[T]]) -> T:
        """Run ``fn`` under the breaker.

        Args:
            fn: Coroutine factory for the protected call.

        Returns:
            What ``fn`` returns.

        Raises:
            BreakerOpenError: If the call is refused.
        """
        permit = self.acquire()
        try:
            result = await fn()
        except Exception as exc:
            self.record_failure(permit, exc)
            raise
        except BaseException:
            self.release(permit)
            raise
        self.record_success(permit)
        return result

    def _prune(self, now: float) -> None:
        cutoff = now - self._config.window_s
        failures = self._bucket.failures
        while failures and failures[0] <= cutoff:
            failures.popleft()

    def _transition(self, to_state: BreakerState, reason: str) -> None:
        from_state = self._bucket.state
        self._bucket.state = to_state
        event = TransitionEvent(
            breaker_key=self._key,
            from_state=from_state,
            to_state=to_state,
            reason=reason,
            failures_in_window=len(self._bucket.failures),
            occurred_at=self._clock.now(),
        )
        logger.info(
            "breaker.transition",
            breaker=self._key,
            from_state=from_state.value,
            to_state=to_state.value,
            reason=reason,
        )
        self._sink.emit(event)


class BreakerRegistry:
    """One breaker per key, created on first use with shared config and sink."""

    def __init__(
        self, config: BreakerConfig, *, clock: Clock | None = None, sink: TransitionSink | None = None
    ) -> None:
        """Create the registry.

        Args:
            config: Applied to every breaker.
            clock: Shared time source.
            sink: Shared transition sink.
        """
        self._config = config
        self._clock = clock or SystemClock()
        self._sink = sink or NullSink()
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, key: str) -> CircuitBreaker:
        """Return the breaker for ``key``, creating it closed if needed.

        Args:
            key: Breaker key (model name).

        Returns:
            The breaker.
        """
        breaker = self._breakers.get(key)
        if breaker is None:
            breaker = CircuitBreaker(key, self._config, clock=self._clock, sink=self._sink)
            self._breakers[key] = breaker
        return breaker
