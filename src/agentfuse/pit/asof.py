"""The ``asof`` contract: required, timezone-aware, applied to both time axes."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

MARKET_TZ = ZoneInfo("America/New_York")
SESSION_CLOSE = time(16, 0)

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class PitAsofError(ValueError):
    """A point-in-time read was attempted without a usable ``asof``."""


def require_asof(asof: object, *, context: str) -> datetime:
    """Return ``asof`` if it is a timezone-aware datetime; refuse anything else.

    There is no "latest" default. A reader that falls back to now() when ``asof`` is
    missing gives a backtest tomorrow's data, so a missing bound is an error.

    Args:
        asof: The decision instant.
        context: Call site, quoted in the error.

    Returns:
        ``asof`` unchanged.

    Raises:
        PitAsofError: ``asof`` is missing, not a datetime, or naive.
    """
    if asof is None:
        raise PitAsofError(f"{context}: a point-in-time read needs an asof bound")
    if not isinstance(asof, datetime):
        raise PitAsofError(f"{context}: asof must be a datetime, got {type(asof).__name__}")
    if asof.tzinfo is None or asof.utcoffset() is None:
        raise PitAsofError(f"{context}: asof must be timezone-aware")
    return asof


def is_visible(*, event_time: datetime, knowledge_time: datetime, asof: datetime) -> bool:
    """Whether a row could be used by a decision made at ``asof``.

    Args:
        event_time: When the thing happened.
        knowledge_time: When it became knowable.
        asof: The decision instant.

    Returns:
        ``event_time <= asof and knowledge_time <= asof``.
    """
    bound = require_asof(asof, context="is_visible")
    return event_time <= bound and knowledge_time <= bound


def knowable_at(knowledge_time: datetime, asof: datetime, *, subject: str) -> datetime:
    """Refuse a value stamped with knowledge the decision could not have had.

    Args:
        knowledge_time: When the producer learned the value.
        asof: The decision instant the value is being used for.
        subject: What the value is, quoted in the error.

    Returns:
        ``knowledge_time`` unchanged.

    Raises:
        PitAsofError: Either instant is naive, or the knowledge postdates ``asof``.
    """
    bound = require_asof(asof, context=f"knowable_at({subject})")
    if knowledge_time.tzinfo is None:
        raise PitAsofError(f"knowable_at({subject}): knowledge_time is naive")
    if knowledge_time > bound:
        raise PitAsofError(
            f"knowable_at({subject}): known at {knowledge_time.isoformat()}, after asof {bound.isoformat()}"
        )
    return knowledge_time


def session_close(day: date) -> datetime:
    """The instant (UTC) a regular session's closing values become knowable.

    Daylight saving is handled by the time zone database, not by a fixed offset.
    Holidays are not modelled: this is an illustrative calendar.

    Args:
        day: Session date.

    Returns:
        16:00 New York time on ``day``, in UTC.
    """
    return datetime.combine(day, SESSION_CLOSE, tzinfo=MARKET_TZ).astimezone(UTC)


def last_completed_session(asof: datetime) -> date:
    """The latest weekday whose close is at or before ``asof``.

    Args:
        asof: The decision instant.

    Returns:
        A session date.
    """
    bound = require_asof(asof, context="last_completed_session")
    day = bound.astimezone(MARKET_TZ).date()
    while day.weekday() >= 5 or session_close(day) > bound:
        day -= timedelta(days=1)
    return day


def plain_identifier(name: str) -> str:
    """Refuse anything but a lowercase SQL identifier (no quoting, no dots).

    Args:
        name: Candidate identifier.

    Returns:
        ``name`` unchanged.

    Raises:
        PitAsofError: ``name`` is not a plain identifier.
    """
    if not _IDENTIFIER.fullmatch(name):
        raise PitAsofError(f"{name!r} is not a plain SQL identifier")
    return name


def asof_latest_sql(*, table: str, key_column: str, columns: Sequence[str]) -> str:
    """Render the bitemporal latest-row query; ``$1`` is the key, ``$2`` is ``asof``.

    For the key, it picks the newest event visible at ``asof`` and, of that event's
    versions, the newest one already known at ``asof``.

    Args:
        table: Table name (plain identifier).
        key_column: Key column (plain identifier).
        columns: Selected columns (plain identifiers).

    Returns:
        The SQL text.
    """
    select = ", ".join(plain_identifier(c) for c in columns)
    return (
        f"SELECT {select} FROM {plain_identifier(table)} "  # noqa: S608 - identifiers validated above
        f"WHERE {plain_identifier(key_column)} = $1 AND event_time <= $2 AND knowledge_time <= $2 "
        "ORDER BY event_time DESC, knowledge_time DESC LIMIT 1"
    )
