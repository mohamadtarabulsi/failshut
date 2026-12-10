"""Non-blocking telemetry: a bounded queue that drops when full, drained by one task.

``emit`` is synchronous and O(1). It never awaits, never raises and never blocks the
caller, whatever the writer is doing. When the writer is slow and the queue fills, new
events are dropped and counted. Losing a telemetry row is acceptable; adding latency to
(or an exception into) a money-path call is not.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable

import structlog

from failclosed.core.db import DB_ERRORS, ConnectionSource
from failclosed.llm.circuit_breaker import TransitionEvent

logger = structlog.get_logger(__name__)


class BoundedTelemetrySink:
    """Queue transitions and persist them in the background."""

    def __init__(
        self,
        writer: Callable[[TransitionEvent], Awaitable[None]],
        *,
        maxsize: int,
        write_timeout_s: float,
    ) -> None:
        """Create the sink. Call :meth:`start` inside a running loop to begin draining.

        Args:
            writer: Persists one event. May raise the errors in ``DB_ERRORS``.
            maxsize: Queue bound; events beyond it are dropped.
            write_timeout_s: Timeout per write.
        """
        if maxsize <= 0 or write_timeout_s <= 0:
            raise ValueError("maxsize and write_timeout_s must be positive")
        self._writer = writer
        self._queue: asyncio.Queue[TransitionEvent] = asyncio.Queue(maxsize=maxsize)
        self._timeout = write_timeout_s
        self._task: asyncio.Task[None] | None = None
        self.dropped = 0
        self.written = 0
        self.failed = 0

    def emit(self, event: TransitionEvent) -> None:
        """Enqueue ``event`` or drop it if the queue is full. Never blocks.

        Args:
            event: The transition.
        """
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1

    def start(self) -> None:
        """Start the drain task. Idempotent."""
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._drain(), name="breaker-telemetry")

    async def aclose(self, *, drain_timeout_s: float = 1.0) -> None:
        """Give queued events up to ``drain_timeout_s`` to persist, then stop.

        Args:
            drain_timeout_s: Longest wait for the queue to empty.
        """
        if self._task is None:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._queue.join(), timeout=drain_timeout_s)
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _drain(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                await asyncio.wait_for(self._writer(event), timeout=self._timeout)
                self.written += 1
            except DB_ERRORS as exc:
                self.failed += 1
                logger.warning(
                    "telemetry.write_failed", breaker=event.breaker_key, error_type=type(exc).__name__
                )
            finally:
                self._queue.task_done()


class TransitionWriter:
    """Writes transitions to the ``breaker_transitions`` table."""

    def __init__(self, db: ConnectionSource, *, timeout_s: float) -> None:
        """Create the writer.

        Args:
            db: Connection source.
            timeout_s: Statement timeout.
        """
        self._db = db
        self._timeout = timeout_s

    async def __call__(self, event: TransitionEvent) -> None:
        """Insert one transition row.

        Args:
            event: The transition.
        """
        async with self._db.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO breaker_transitions
                    (breaker_key, from_state, to_state, reason, failures_in_window, occurred_at)
                VALUES ($1, $2, $3, $4, $5, $6)
                """,
                event.breaker_key,
                event.from_state.value,
                event.to_state.value,
                event.reason,
                event.failures_in_window,
                event.occurred_at,
                timeout=self._timeout,
            )
