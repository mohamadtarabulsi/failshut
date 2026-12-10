"""Bitemporal reads: the value a decision at ``asof`` could have seen, and nothing newer."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from failclosed.core.db import ConnectionSource
from failclosed.pit.asof import PitAsofError, asof_latest_sql, require_asof


class PitConflictError(ValueError):
    """A version already recorded with another value: history is appended, never rewritten."""


_LATEST = asof_latest_sql(
    table="pit_observations", key_column="series_id", columns=("event_time", "knowledge_time", "value")
)


@dataclass(frozen=True)
class Observation:
    """One version of one observation.

    Attributes:
        event_time: When the thing happened. Timezone-aware: a naive time would be read
            as UTC, which moves a local-time value earlier or later than it was.
        knowledge_time: When it became knowable; timezone-aware, like ``event_time``.
        value: The value, a finite ``Decimal``.
    """

    event_time: datetime
    knowledge_time: datetime
    value: Decimal


def _require_aware(instant: object, *, name: str, context: str) -> datetime:
    """Return ``instant`` if it is a timezone-aware datetime; refuse anything else."""
    if not isinstance(instant, datetime):
        raise PitAsofError(f"{context}: {name} must be a datetime, got {type(instant).__name__}")
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise PitAsofError(f"{context}: {name} must be timezone-aware (a naive time would be stored as UTC)")
    return instant


def _require_finite(value: object, *, context: str) -> None:
    """Refuse NaN and the infinities: NaN never equals itself, so a rerun could not match it."""
    if isinstance(value, Decimal):
        finite = value.is_finite()
    elif isinstance(value, float):
        finite = math.isfinite(value)
    else:
        return  # anything else is converted, or refused, by the driver
    if not finite:
        raise ValueError(f"{context}: value must be a finite number, got {value}")


class PitStore:
    """Reads and appends ``pit_observations``."""

    def __init__(self, db: ConnectionSource, *, timeout_s: float) -> None:
        """Create the store.

        Args:
            db: Connection source.
            timeout_s: Statement timeout.
        """
        self._db = db
        self._timeout = timeout_s

    async def record(self, series: str, observation: Observation) -> bool:
        """Append a version (a restatement is a later ``knowledge_time``).

        Recording the same version again is a no-op, so a load can be rerun. A version is
        never rewritten: a different value for the same event and knowledge times is
        refused, because a read already made at that instant saw the first one.

        Args:
            series: Series id.
            observation: The version.

        Returns:
            ``True`` if the version was new, ``False`` if it was already recorded.

        Raises:
            PitAsofError: A time is naive or not a datetime, or the value claims to be
                known before it happened. Nothing is written.
            PitConflictError: This version is already recorded with another value.
            ValueError: The value is NaN or infinite. Nothing is written.
        """
        context = f"PitStore.record({series})"
        event_time = _require_aware(observation.event_time, name="event_time", context=context)
        knowledge_time = _require_aware(observation.knowledge_time, name="knowledge_time", context=context)
        _require_finite(observation.value, context=context)
        if knowledge_time < event_time:
            raise PitAsofError(f"{series}: knowledge_time precedes event_time")
        key = (series, event_time, knowledge_time)
        async with self._db.acquire() as conn:
            inserted = await conn.fetchval(
                "INSERT INTO pit_observations (series_id, event_time, knowledge_time, value) "
                "VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (series_id, event_time, knowledge_time) DO NOTHING RETURNING true",
                *key,
                observation.value,
                timeout=self._timeout,
            )
            if inserted:
                return True
            stored = await conn.fetchval(
                "SELECT value FROM pit_observations"  # pit: exempt one version, read by its full key
                " WHERE series_id = $1 AND event_time = $2 AND knowledge_time = $3",
                *key,
                timeout=self._timeout,
            )
        if stored != observation.value:
            raise PitConflictError(
                f"{series}: the version known at {observation.knowledge_time.isoformat()} is already "
                f"recorded as {stored}, not {observation.value}; record a restatement at a later "
                "knowledge_time instead"
            )
        return False

    async def latest(self, series: str, *, asof: datetime) -> Observation | None:
        """The newest observation visible at ``asof``, in its newest version known then.

        Args:
            series: Series id.
            asof: The decision instant (required, timezone-aware).

        Returns:
            The observation, or ``None`` if nothing was visible.
        """
        bound = require_asof(asof, context=f"PitStore.latest({series})")
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(_LATEST, series, bound, timeout=self._timeout)
        return None if row is None else Observation(row["event_time"], row["knowledge_time"], row["value"])

    async def history(self, series: str, *, asof: datetime, since: datetime) -> list[Observation]:
        """Every event since ``since`` visible at ``asof``, each in its newest version known then.

        Args:
            series: Series id.
            asof: The decision instant (required, timezone-aware).
            since: Earliest event time (timezone-aware).

        Returns:
            Observations in event order.

        Raises:
            PitAsofError: ``asof`` or ``since`` is missing or naive.
        """
        context = f"PitStore.history({series})"
        bound = require_asof(asof, context=context)
        since = _require_aware(since, name="since", context=context)
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT ON (event_time) event_time, knowledge_time, value
                  FROM pit_observations
                 WHERE series_id = $1 AND event_time >= $3
                   AND event_time <= $2 AND knowledge_time <= $2
                 ORDER BY event_time, knowledge_time DESC
                """,
                series,
                bound,
                since,
                timeout=self._timeout,
            )
        return [Observation(r["event_time"], r["knowledge_time"], r["value"]) for r in rows]
