"""Clocks: wall time for records, monotonic time for intervals, and a manual clock for tests.

Windows, cooldowns and token buckets use the monotonic clock, so a wall-clock jump
cannot open or close a breaker. Ledger rows and audit lines use timezone-aware UTC.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    """Source of wall and monotonic time."""

    def now(self) -> datetime:
        """Return the current time as a timezone-aware UTC datetime."""
        ...

    def monotonic(self) -> float:
        """Return seconds on a monotonic clock."""
        ...


class SystemClock:
    """The real clock."""

    def now(self) -> datetime:
        """Return the current UTC time."""
        return datetime.now(UTC)

    def monotonic(self) -> float:
        """Return ``time.monotonic()``."""
        return time.monotonic()


class ManualClock:
    """A clock that only moves when told to. Used by tests and the demo."""

    def __init__(self, start: datetime | None = None, monotonic_start: float = 1_000.0) -> None:
        """Create the clock.

        Args:
            start: Initial wall time; must be timezone-aware. Defaults to 2026-01-15 12:00 UTC.
            monotonic_start: Initial monotonic reading.
        """
        initial = start or datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
        if initial.tzinfo is None:
            raise ValueError("ManualClock needs a timezone-aware start time")
        self._now = initial.astimezone(UTC)
        self._mono = monotonic_start

    def now(self) -> datetime:
        """Return the current manual wall time."""
        return self._now

    def monotonic(self) -> float:
        """Return the current manual monotonic reading."""
        return self._mono

    def advance(self, seconds: float) -> None:
        """Move both clocks forward.

        Args:
            seconds: How far to move; must not be negative.
        """
        if seconds < 0:
            raise ValueError("a clock cannot move backwards")
        self._mono += seconds
        self._now += timedelta(seconds=seconds)

    def set_wall(self, when: datetime) -> None:
        """Jump the wall clock (e.g. across a month boundary) without touching monotonic time.

        Args:
            when: The new timezone-aware wall time.
        """
        if when.tzinfo is None:
            raise ValueError("wall time must be timezone-aware")
        self._now = when.astimezone(UTC)
