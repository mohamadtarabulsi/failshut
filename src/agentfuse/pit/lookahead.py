"""Lookahead checks for a (features, decision) frame and for train/test windows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum


class ViolationKind(StrEnum):
    """Why a row or a window was rejected."""

    FEATURE_AFTER_DECISION = "feature_after_decision"
    SAME_INSTANT = "same_instant"
    UNKNOWN_TIMESTAMP = "unknown_timestamp"
    EMBARGO_BREACH = "embargo_breach"
    WINDOW_OVERLAP = "window_overlap"


@dataclass(frozen=True)
class Violation:
    """One rejected column in one row, or one rejected window pair."""

    kind: ViolationKind
    column: str
    row: int
    detail: str


class LookaheadError(ValueError):
    """A frame or split would let the future into training."""

    def __init__(self, violations: Sequence[Violation]) -> None:
        """Wrap the violations.

        Args:
            violations: What was found (non-empty).
        """
        self.violations = tuple(violations)
        first = self.violations[0]
        super().__init__(
            f"{len(self.violations)} lookahead violation(s); first: row {first.row} "
            f"{first.column}: {first.kind.value} ({first.detail})"
        )


@dataclass(frozen=True)
class FeatureRow:
    """A decision instant and the knowledge time of each feature it used.

    A column whose knowledge time could not be measured is given as ``None``; it is
    rejected, because a row that cannot be shown leak-free is treated as leaking.
    """

    decision_at: datetime
    feature_known_at: Mapping[str, datetime | None] = field(default_factory=dict)


def check_rows(rows: Sequence[FeatureRow], *, allow_same_instant: bool = False) -> list[Violation]:
    """Check that every feature was known strictly before its decision.

    Args:
        rows: The frame.
        allow_same_instant: Accept a feature known at exactly the decision instant.

    Returns:
        The violations (empty when clean).
    """
    found: list[Violation] = []
    for index, row in enumerate(rows):
        for column, known_at in row.feature_known_at.items():
            if known_at is None:
                found.append(Violation(ViolationKind.UNKNOWN_TIMESTAMP, column, index, "no knowledge time"))
            elif known_at > row.decision_at:
                detail = f"known {known_at.isoformat()} > decision {row.decision_at.isoformat()}"
                found.append(Violation(ViolationKind.FEATURE_AFTER_DECISION, column, index, detail))
            elif known_at == row.decision_at and not allow_same_instant:
                detail = "known at the decision instant"
                found.append(Violation(ViolationKind.SAME_INSTANT, column, index, detail))
    return found


def check_window_gap(
    train: tuple[datetime, datetime], test: tuple[datetime, datetime], *, embargo: timedelta
) -> list[Violation]:
    """Check that train and test windows do not overlap and are ``embargo`` apart.

    Args:
        train: Train window ``(start, end)``.
        test: Test window ``(start, end)``.
        embargo: Minimum gap, in either order.

    Returns:
        The violations (empty when clean).

    Raises:
        ValueError: The embargo is negative or a window ends before it starts.
    """
    if embargo < timedelta(0):
        raise ValueError("embargo must be non-negative")
    (train_start, train_end), (test_start, test_end) = train, test
    if train_end < train_start or test_end < test_start:
        raise ValueError("a window ends before it starts")
    if train_end < test_start:
        gap = test_start - train_end
    elif test_end < train_start:
        gap = train_start - test_end
    else:
        return [Violation(ViolationKind.WINDOW_OVERLAP, "<windows>", 0, "train and test overlap")]
    if gap < embargo:
        return [Violation(ViolationKind.EMBARGO_BREACH, "<windows>", 0, f"gap {gap} < embargo {embargo}")]
    return []


def require_clean(violations: Sequence[Violation]) -> None:
    """Raise if anything was found.

    Args:
        violations: Output of a check.

    Raises:
        LookaheadError: ``violations`` is non-empty.
    """
    if violations:
        raise LookaheadError(violations)
