"""Circuit breaker: sliding window, one half-open probe, ignored errors, non-blocking telemetry."""

import asyncio
from datetime import datetime

import asyncpg
import pytest

from failclosed.core.clock import ManualClock
from failclosed.core.db import SingleConnectionSource
from failclosed.llm.circuit_breaker import (
    BreakerConfig,
    BreakerRegistry,
    BreakerState,
    CircuitBreaker,
    TransitionEvent,
)
from failclosed.llm.errors import BreakerOpenError, ProviderUnavailableError, ProviderValidationError
from failclosed.llm.telemetry import BoundedTelemetrySink, TransitionWriter

BOOM = ProviderUnavailableError("upstream 503")


class ListSink:
    def __init__(self) -> None:
        self.events: list[TransitionEvent] = []

    def emit(self, event: TransitionEvent) -> None:
        self.events.append(event)


def make(clock: ManualClock, sink: ListSink | None = None, **overrides: object) -> CircuitBreaker:
    config = BreakerConfig(failure_threshold=3, window_s=10.0, cooldown_s=5.0, **overrides)  # type: ignore[arg-type]
    return CircuitBreaker("model-a", config, clock=clock, sink=sink)


def fail(breaker: CircuitBreaker, exc: BaseException = BOOM) -> None:
    breaker.record_failure(breaker.acquire(), exc)


def test_opens_when_threshold_failures_fall_inside_the_window(clock: ManualClock) -> None:
    sink = ListSink()
    breaker = make(clock, sink)
    fail(breaker)
    fail(breaker)
    assert breaker.state is BreakerState.CLOSED
    fail(breaker)
    assert breaker.state is BreakerState.OPEN
    assert [(e.from_state, e.to_state, e.reason) for e in sink.events] == [
        (BreakerState.CLOSED, BreakerState.OPEN, "threshold_reached")
    ]


def test_failures_older_than_the_window_expire(clock: ManualClock) -> None:
    breaker = make(clock)
    fail(breaker)
    fail(breaker)
    clock.advance(10.0)
    fail(breaker)
    assert breaker.state is BreakerState.CLOSED
    assert breaker.failures_in_window == 1


def test_success_does_not_reset_the_count_so_flapping_still_trips(clock: ManualClock) -> None:
    breaker = make(clock)
    for _ in range(3):
        fail(breaker)
        if breaker.state is BreakerState.CLOSED:
            breaker.record_success(breaker.acquire())
    assert breaker.state is BreakerState.OPEN


async def test_open_breaker_refuses_fast_without_calling(clock: ManualClock) -> None:
    breaker = make(clock)
    for _ in range(3):
        fail(breaker)
    called = False

    async def upstream() -> str:
        nonlocal called
        called = True
        return "ok"

    with pytest.raises(BreakerOpenError):
        await breaker.call(upstream)
    assert not called


def test_exactly_one_probe_after_cooldown_others_refused(clock: ManualClock) -> None:
    breaker = make(clock)
    for _ in range(3):
        fail(breaker)
    clock.advance(4.9)
    with pytest.raises(BreakerOpenError):
        breaker.acquire()
    clock.advance(0.1)
    probe = breaker.acquire()
    assert probe.probe
    assert breaker.state is BreakerState.HALF_OPEN
    for _ in range(5):
        with pytest.raises(BreakerOpenError):
            breaker.acquire()
    breaker.record_success(probe)
    assert breaker.state is BreakerState.CLOSED
    assert breaker.failures_in_window == 0
    assert not breaker.acquire().probe


def test_probe_failure_reopens_with_a_fresh_cooldown(clock: ManualClock) -> None:
    sink = ListSink()
    breaker = make(clock, sink)
    for _ in range(3):
        fail(breaker)
    clock.advance(5.0)
    breaker.record_failure(breaker.acquire(), BOOM)
    assert breaker.state is BreakerState.OPEN
    clock.advance(4.0)
    with pytest.raises(BreakerOpenError):
        breaker.acquire()
    assert [e.reason for e in sink.events] == ["threshold_reached", "cooldown_elapsed", "probe_failed"]


def test_ignored_exceptions_count_as_neither_outcome(clock: ManualClock) -> None:
    breaker = make(clock, ignored_exceptions=(ProviderValidationError,))
    for _ in range(10):
        fail(breaker, ProviderValidationError("bad request"))
    assert breaker.state is BreakerState.CLOSED
    assert breaker.failures_in_window == 0
    for _ in range(3):
        fail(breaker)
    clock.advance(5.0)
    probe = breaker.acquire()
    breaker.record_failure(probe, ProviderValidationError("bad request"))
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.acquire().probe, "an ignored probe frees the slot for the next caller"


async def test_cancelled_probe_frees_the_slot(clock: ManualClock) -> None:
    breaker = make(clock)
    for _ in range(3):
        fail(breaker)
    clock.advance(5.0)

    async def hang() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(breaker.call(hang))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert breaker.acquire().probe


def test_registry_gives_one_breaker_per_model(clock: ManualClock) -> None:
    registry = BreakerRegistry(BreakerConfig(failure_threshold=1), clock=clock)
    registry.get("model-a").record_failure(registry.get("model-a").acquire(), BOOM)
    assert registry.get("model-a").state is BreakerState.OPEN
    assert registry.get("model-b").state is BreakerState.CLOSED


async def test_telemetry_queue_drops_when_full_and_never_blocks(clock: ManualClock) -> None:
    gate = asyncio.Event()

    async def slow_writer(event: TransitionEvent) -> None:
        await gate.wait()

    sink = BoundedTelemetrySink(writer=slow_writer, maxsize=2, write_timeout_s=5)
    sink.start()
    breaker = CircuitBreaker(
        "model-a", BreakerConfig(failure_threshold=1, cooldown_s=1), clock=clock, sink=sink
    )
    fail(breaker)  # closed -> open
    for _ in range(6):
        clock.advance(1.0)
        fail(breaker)  # open -> half_open -> open: two events per probe
    # 13 events into a queue of 2 with the writer stuck: the breaker never waited.
    assert sink.dropped >= 10
    gate.set()
    await sink.aclose()


async def test_transitions_are_persisted(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, clock: ManualClock
) -> None:
    sink = BoundedTelemetrySink(writer=TransitionWriter(db, timeout_s=5), maxsize=16, write_timeout_s=5)
    sink.start()
    breaker = CircuitBreaker(
        "model-a", BreakerConfig(failure_threshold=1, cooldown_s=1), clock=clock, sink=sink
    )
    fail(breaker)
    clock.advance(1.0)
    breaker.record_success(breaker.acquire())
    await sink.aclose()
    rows = await db_conn.fetch(
        "SELECT from_state, to_state, reason, occurred_at FROM breaker_transitions"
        " WHERE breaker_key = $1 ORDER BY id",
        "model-a",
    )
    assert [(r["from_state"], r["to_state"], r["reason"]) for r in rows] == [
        ("closed", "open", "threshold_reached"),
        ("open", "half_open", "cooldown_elapsed"),
        ("half_open", "closed", "probe_succeeded"),
    ]
    assert all(isinstance(r["occurred_at"], datetime) for r in rows)
    assert sink.written == 3
