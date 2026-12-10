"""Bitemporal reads: the value a decision at ``asof`` could have seen, and nothing newer."""

from __future__ import annotations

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
    """One version of one observation."""

    event_time: datetime
    knowledge_time: datetime
    value: Decimal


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
            PitAsofError: The value claims to be known before it happened.
            PitConflictError: This version is already recorded with another value.
        """
        if observation.knowledge_time < observation.event_time:
            raise PitAsofError(f"{series}: knowledge_time precedes event_time")
        key = (series, observation.event_time, observation.knowledge_time)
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
            since: Earliest event time.

        Returns:
            Observations in event order.
        """
        bound = require_asof(asof, context=f"PitStore.history({series})")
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
