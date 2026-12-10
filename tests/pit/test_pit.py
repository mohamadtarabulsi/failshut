"""Point-in-time guards: required asof, both time axes, lookahead, purged CV."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import asyncpg
import pytest

from failclosed.core.db import SingleConnectionSource
from failclosed.pit.asof import (
    PitAsofError,
    asof_latest_sql,
    is_visible,
    knowable_at,
    last_completed_session,
    require_asof,
    session_close,
)
from failclosed.pit.cv import purged_kfold
from failclosed.pit.lookahead import (
    FeatureRow,
    LookaheadError,
    ViolationKind,
    check_rows,
    check_window_gap,
    require_clean,
)
from failclosed.pit.store import Observation, PitConflictError, PitStore

T0 = datetime(2026, 3, 2, 21, 0, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.mark.parametrize("bad", [None, "2026-03-02", date(2026, 3, 2), datetime(2026, 3, 2, 12, 0)])
def test_asof_is_required_and_timezone_aware(bad: object) -> None:
    with pytest.raises(PitAsofError):
        require_asof(bad, context="test")
    assert require_asof(T0, context="test") is T0


def test_visibility_needs_both_axes() -> None:
    assert is_visible(event_time=T0, knowledge_time=T0, asof=T0)
    assert not is_visible(event_time=T0, knowledge_time=T0 + DAY, asof=T0), "published after the decision"
    assert not is_visible(event_time=T0 + DAY, knowledge_time=T0 + DAY, asof=T0)
    with pytest.raises(PitAsofError):
        knowable_at(T0 + timedelta(seconds=1), T0, subject="x")
    assert knowable_at(T0, T0, subject="x") == T0


def test_session_close_follows_daylight_saving() -> None:
    assert session_close(date(2026, 1, 15)).hour == 21, "EST: 16:00 is 21:00 UTC"
    assert session_close(date(2026, 7, 15)).hour == 20, "EDT: 16:00 is 20:00 UTC"
    assert last_completed_session(datetime(2026, 3, 9, 19, 59, tzinfo=UTC)) == date(2026, 3, 6)
    assert last_completed_session(datetime(2026, 3, 9, 20, 0, tzinfo=UTC)) == date(2026, 3, 9)


def test_sql_identifiers_are_validated() -> None:
    sql = asof_latest_sql(table="pit_observations", key_column="series_id", columns=["value"])
    assert "event_time <= $2 AND knowledge_time <= $2" in sql
    with pytest.raises(PitAsofError):
        asof_latest_sql(table="pit_observations; DROP TABLE x", key_column="series_id", columns=["value"])


async def test_a_restatement_is_invisible_until_it_was_published(db: SingleConnectionSource) -> None:
    store = PitStore(db, timeout_s=5)
    await store.record("demo.gdp", Observation(T0, T0, Decimal("2.1")))
    await store.record("demo.gdp", Observation(T0, T0 + 10 * DAY, Decimal("1.4")))  # restated later
    await store.record("demo.gdp", Observation(T0 + 30 * DAY, T0 + 31 * DAY, Decimal("2.9")))

    before = await store.latest("demo.gdp", asof=T0 + 5 * DAY)
    after = await store.latest("demo.gdp", asof=T0 + 10 * DAY)
    later = await store.latest("demo.gdp", asof=T0 + 30 * DAY)
    assert before is not None
    assert before.value == Decimal("2.1")
    assert after is not None
    assert after.value == Decimal("1.4")
    assert later is not None
    assert later.event_time == T0, "the new event happened but was not yet published"
    assert await store.latest("demo.gdp", asof=T0 - DAY) is None

    history = await store.history("demo.gdp", asof=T0 + 40 * DAY, since=T0 - DAY)
    assert [h.value for h in history] == [Decimal("1.4"), Decimal("2.9")]
    with pytest.raises(PitAsofError):
        await store.latest("demo.gdp", asof=None)  # type: ignore[arg-type]
    with pytest.raises(PitAsofError):
        await store.record("demo.gdp", Observation(T0, T0 - DAY, Decimal(1)))


async def test_recording_the_same_version_again_is_a_no_op_and_a_rewrite_is_refused(
    db: SingleConnectionSource, db_conn: asyncpg.Connection
) -> None:
    store = PitStore(db, timeout_s=5)
    first = Observation(T0, T0 + DAY, Decimal("120.0"))
    assert await store.record("demo.revenue", first) is True
    assert await store.record("demo.revenue", Observation(T0, T0 + DAY, Decimal("120"))) is False, "a rerun"
    with pytest.raises(PitConflictError, match=r"already recorded as 120\.0, not 95"):
        await store.record("demo.revenue", Observation(T0, T0 + DAY, Decimal("95")))
    rows = await db_conn.fetch("SELECT value FROM pit_observations WHERE series_id = 'demo.revenue'")
    assert [row["value"] for row in rows] == [Decimal("120.0")]
    assert await store.record("demo.revenue", Observation(T0, T0 + 2 * DAY, Decimal("95"))) is True


NAIVE_T0 = T0.replace(tzinfo=None)


@pytest.mark.parametrize(
    ("event_time", "knowledge_time"),
    [(NAIVE_T0, NAIVE_T0), (T0, NAIVE_T0 + DAY), (NAIVE_T0, T0 + DAY)],
    ids=["both-naive", "naive-knowledge", "naive-event"],
)
async def test_a_naive_time_is_refused_before_anything_is_written(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, event_time: datetime, knowledge_time: datetime
) -> None:
    # A loader's local wall-clock time, stored as if it were UTC, would be visible hours early.
    store = PitStore(db, timeout_s=5)
    with pytest.raises(PitAsofError, match="must be timezone-aware"):
        await store.record("demo.naive", Observation(event_time, knowledge_time, Decimal("42")))
    assert await db_conn.fetchval("SELECT count(*) FROM pit_observations WHERE series_id = 'demo.naive'") == 0


async def test_history_refuses_a_naive_since(db: SingleConnectionSource) -> None:
    store = PitStore(db, timeout_s=5)
    with pytest.raises(PitAsofError, match="since must be timezone-aware"):
        await store.history("demo.naive", asof=T0, since=NAIVE_T0 - DAY)


@pytest.mark.parametrize(
    "value", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), float("nan"), float("inf")]
)
async def test_a_value_that_is_not_finite_is_refused_before_anything_is_written(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, value: Decimal
) -> None:
    # NaN never equals itself, so a rerun of a load that holds one could not be told from a rewrite.
    store = PitStore(db, timeout_s=5)
    with pytest.raises(ValueError, match="must be a finite number"):
        await store.record("demo.nan", Observation(T0, T0, value))
    assert await db_conn.fetchval("SELECT count(*) FROM pit_observations WHERE series_id = 'demo.nan'") == 0


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
async def test_the_table_refuses_a_value_that_is_not_finite_from_any_writer(
    db_conn: asyncpg.Connection, value: str
) -> None:
    # A bulk load that bypasses PitStore.record must not hand a decision a NaN either.
    with pytest.raises(asyncpg.CheckViolationError, match="pit_observations_value_finite"):
        async with db_conn.transaction():  # a savepoint inside the test's transaction
            await db_conn.execute(
                "INSERT INTO pit_observations (series_id, event_time, knowledge_time, value)"
                " VALUES ('demo.bulk', $1, $1, $2::numeric)",
                T0,
                value,
            )
    assert await PitStore(SingleConnectionSource(db_conn), timeout_s=5).latest("demo.bulk", asof=T0) is None


def test_lookahead_check_flags_features_known_too_late() -> None:
    rows = [
        FeatureRow(T0, {"momentum": T0 - DAY, "earnings": T0 - DAY}),
        FeatureRow(T0, {"momentum": T0 - DAY, "earnings": T0 + DAY}),
        FeatureRow(T0, {"momentum": T0, "earnings": None}),
    ]
    found = check_rows(rows)
    assert [(v.row, v.column, v.kind) for v in found] == [
        (1, "earnings", ViolationKind.FEATURE_AFTER_DECISION),
        (2, "momentum", ViolationKind.SAME_INSTANT),
        (2, "earnings", ViolationKind.UNKNOWN_TIMESTAMP),
    ]
    assert len(check_rows(rows, allow_same_instant=True)) == 2
    with pytest.raises(LookaheadError, match="3 lookahead"):
        require_clean(found)
    require_clean(check_rows(rows[:1]))


def test_window_gap_needs_the_embargo_in_either_order() -> None:
    train, embargo = (T0, T0 + 10 * DAY), 2 * DAY
    assert check_window_gap(train, (T0 + 12 * DAY, T0 + 20 * DAY), embargo=embargo) == []
    assert (
        check_window_gap(train, (T0 + 11 * DAY, T0 + 20 * DAY), embargo=embargo)[0].kind
        is ViolationKind.EMBARGO_BREACH
    )
    assert (
        check_window_gap(train, (T0 - 9 * DAY, T0 - DAY), embargo=embargo)[0].kind
        is ViolationKind.EMBARGO_BREACH
    )
    assert (
        check_window_gap(train, (T0 + 5 * DAY, T0 + 20 * DAY), embargo=embargo)[0].kind
        is ViolationKind.WINDOW_OVERLAP
    )


def test_purged_kfold_never_trains_on_a_label_that_overlaps_the_test_span() -> None:
    horizon, embargo = 3 * DAY, 2 * DAY
    samples = [(T0 + i * DAY, T0 + i * DAY + horizon) for i in range(30)]
    folds = purged_kfold(samples, n_splits=5, embargo=embargo)
    assert sorted(i for fold in folds for i in fold.test) == list(range(30))
    for fold in folds:
        span_start = samples[fold.test[0]][0]
        span_end = max(samples[i][1] for i in fold.test)
        for i in fold.train:
            start, end = samples[i]
            assert end < span_start or start > span_end + embargo, (fold.test, i)
    middle = folds[2]
    assert middle.test == tuple(range(12, 18))
    assert middle.train == (*range(9), *range(23, 30))
    assert 9 not in middle.train, "label window [9, 12] reaches the test span starting at 12"
    assert 22 not in middle.train, "starts within the embargo after the span ends at 20"


@pytest.mark.parametrize(
    ("samples", "splits"),
    [
        ([(T0, T0 + DAY)] * 3, 4),
        ([(T0, T0 + DAY)] * 3, 1),
        ([(T0 + DAY, T0 + DAY), (T0, T0)], 2),
        ([(T0, T0 - DAY), (T0, T0)], 2),
        ([(T0.replace(tzinfo=None), T0.replace(tzinfo=None))] * 2, 2),
    ],
)
def test_purged_kfold_refuses_bad_input(samples: list[tuple[datetime, datetime]], splits: int) -> None:
    with pytest.raises(ValueError):  # noqa: PT011 - each case has its own message
        purged_kfold(samples, n_splits=splits, embargo=DAY)
