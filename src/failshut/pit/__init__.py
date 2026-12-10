"""Point-in-time guards: every read is bounded by an ``asof``, on both time axes.

A row is usable only if ``event_time <= asof AND knowledge_time <= asof``.
"""

from __future__ import annotations

from failshut.pit.asof import (
    PitAsofError,
    asof_latest_sql,
    is_visible,
    knowable_at,
    last_completed_session,
    require_asof,
)
from failshut.pit.cv import (
    Fold,
    purged_kfold,
)
from failshut.pit.lookahead import (
    FeatureRow,
    LookaheadError,
    Violation,
    ViolationKind,
    check_rows,
    check_window_gap,
    require_clean,
)
from failshut.pit.store import (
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
