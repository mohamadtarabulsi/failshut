"""Purged k-fold cross-validation with an embargo.

Each sample's label is observed over ``[start, end]``. A training sample whose label
window overlaps the test fold's span is purged (its label saw test-period prices),
and samples starting within ``embargo`` after the test span are dropped too (serial
correlation leaks forward). Folds are contiguous in time; samples must be sorted.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Fold:
    """Indices into the sample sequence."""

    train: tuple[int, ...]
    test: tuple[int, ...]


def _validate(samples: Sequence[tuple[datetime, datetime]], n_splits: int, embargo: timedelta) -> None:
    if n_splits < 2:
        raise ValueError("n_splits must be at least 2")
    if n_splits > len(samples):
        raise ValueError(f"n_splits {n_splits} exceeds {len(samples)} samples")
    if embargo < timedelta(0):
        raise ValueError("embargo must be non-negative")
    previous: datetime | None = None
    for start, end in samples:
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("sample times must be timezone-aware")
        if end < start:
            raise ValueError("a label window ends before it starts")
        if previous is not None and start < previous:
            raise ValueError("samples must be sorted by start time")
        previous = start


def purged_kfold(
    samples: Sequence[tuple[datetime, datetime]], *, n_splits: int, embargo: timedelta
) -> list[Fold]:
    """Split ``samples`` into purged, embargoed folds.

    Args:
        samples: ``(start, end)`` label windows, sorted by start.
        n_splits: Number of folds.
        embargo: Gap after each test span in which training samples are dropped.

    Returns:
        One fold per split.
    """
    _validate(samples, n_splits, embargo)
    size, extra = divmod(len(samples), n_splits)
    folds: list[Fold] = []
    first = 0
    for split in range(n_splits):
        last = first + size + (1 if split < extra else 0)
        test = range(first, last)
        span_start = samples[first][0]
        span_end = max(samples[i][1] for i in test)
        train = tuple(
            i
            for i, (start, end) in enumerate(samples)
            if i not in test
            and not (start <= span_end and end >= span_start)
            and not (span_end < start <= span_end + embargo)
        )
        folds.append(Fold(train=train, test=tuple(test)))
        first = last
    return folds
