"""Point-in-time guards: every read is bounded by an ``asof``, on both time axes.

A row has two instants: ``event_time`` (when the thing happened) and
``knowledge_time`` (when we could have known it, which restatements move later).
A read at ``asof`` may use a row only if ``event_time <= asof AND knowledge_time <= asof``.
Bounding only the first axis is the classic leak: a restated value, or one published
after the fact, reads as if it had been known all along.

This package serves machine-learning training data and backtests. The agent path (the
gateway, the rails and the MCP server) does not use it.
"""

from __future__ import annotations

from agentfuse.pit.asof import (
    PitAsofError,
    asof_latest_sql,
    is_visible,
    knowable_at,
    last_completed_session,
    require_asof,
)
from agentfuse.pit.cv import (
    Fold,
    purged_kfold,
)
from agentfuse.pit.lookahead import (
    FeatureRow,
    LookaheadError,
    Violation,
    ViolationKind,
    check_rows,
    check_window_gap,
    require_clean,
)
from agentfuse.pit.store import (
    Observation,
    PitConflictError,
    PitStore,
)

__all__ = [
    "FeatureRow",
    "Fold",
    "LookaheadError",
    "Observation",
    "PitAsofError",
    "PitConflictError",
    "PitStore",
    "Violation",
    "ViolationKind",
    "asof_latest_sql",
    "check_rows",
    "check_window_gap",
    "is_visible",
    "knowable_at",
    "last_completed_session",
    "purged_kfold",
    "require_asof",
    "require_clean",
]
