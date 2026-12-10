"""Global spend cap: sum the durable ledger, set a kill flag, refuse every call while it is set.

The flag lives in two places:

* Redis, read on every call (fast path). Engaging writes Redis FIRST so the refusal
  takes effect everywhere at once.
* Postgres (``spend_cap_flags`` plus an append-only ``spend_cap_events`` log), the durable
  record. If Redis loses the key (flush, restart, failover), the next read falls back to
  the durable row, so losing Redis cannot silently clear the flag. The gateway also reads
  the durable row in the transaction that writes each call's ledger row, so a Redis key
  that reads clear while the durable row reads engaged (an engage whose Redis write
  failed, or one written under another key prefix) still refuses every call.

Only an operator clears it (``failclosed-spend-cap clear``). :meth:`evaluate` can engage
the flag but never clears it, even when spend falls back under the cap (for example after
a month rollover). Clearing writes the durable row first and Redis last, so the system
resumes only after the operator's action is on record. A refused clear is recorded too.

If the durable write fails when the flag is engaged (Postgres down), this process keeps
refusing on its own and retries the write on every check until it lands, so a Redis
restart in the meantime cannot quietly resume it. Spend itself cannot go unrecorded: the
gateway writes each attempt's ledger row before calling a provider, and the monthly cap is
checked in that same transaction, so the flag is the operator's stop, not the cap's only guard.

Unreadable state refuses: a Redis error, a durable-read error, or an unknown flag value.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import asyncpg
import redis.asyncio as aioredis
import structlog
from redis.exceptions import RedisError

from failclosed.core.clock import Clock, SystemClock
from failclosed.core.db import DB_ERRORS, ConnectionSource
from failclosed.core.decimal_money import to_non_negative_money
from failclosed.llm.errors import SpendCapEngagedError, SpendFlagUnavailableError
from failclosed.llm.ledger import CostLedger, MonthPosition

logger = structlog.get_logger(__name__)

ENGAGED = "engaged"
CLEAR = "clear"
CLEAR_REFUSED = "clear_refused"


class OperatorRequiredError(PermissionError):
    """Clearing the spend flag needs a named operator and a reason."""


@dataclass(frozen=True)
class SpendFlagRecord:
    """The durable row: the flag's last change and who made it."""

    engaged: bool
    reason: str
    changed_by: str
    changed_at: datetime


class SpendCapGuard:
    """Enforces one global monthly spend cap for a scope."""

    def __init__(
        self,
        db: ConnectionSource,
        redis: aioredis.Redis,
        ledger: CostLedger,
        *,
        monthly_cap_usd: Decimal,
        timeout_s: float,
        scope: str = "global",
        key_prefix: str = "failclosed",
        clock: Clock | None = None,
    ) -> None:
        """Create the guard.

        Args:
            db: Connection source for the durable flag.
            redis: Redis client (configured with timeouts).
            ledger: The durable ledger to sum.
            monthly_cap_usd: The cap (illustrative, not production).
            timeout_s: Statement timeout.
            scope: Flag scope; lets the demo and tests run isolated flags.
            key_prefix: Redis key namespace.
            clock: Time source.
        """
        self._db = db
        self._redis = redis
        self._ledger = ledger
        self._cap = to_non_negative_money(monthly_cap_usd)
        self._timeout = timeout_s
        self._scope = scope
        self._key = f"{key_prefix}:spendcap:{scope}"
        self._clock = clock or SystemClock()
        # (reason, actor) of an engage whose durable write has not landed yet.
        self._durable_pending: tuple[str, str] | None = None

    @property
    def cap_usd(self) -> Decimal:
        """The configured cap."""
        return self._cap

    @property
    def scope(self) -> str:
        """The flag scope this guard reads and writes."""
        return self._scope

    @property
    def redis_key(self) -> str:
        """The Redis key that holds the fast copy of the flag."""
        return self._key

    async def check(self) -> None:
        """Refuse if the flag is engaged or cannot be read.

        Raises:
            SpendCapEngagedError: The flag is set.
            SpendFlagUnavailableError: The flag could not be read.
        """
        if not await self._durable_recorded():
            raise SpendCapEngagedError(f"spend cap engaged for scope {self._scope!r} (not yet recorded)")
        state = await self._read_state()
        if state == ENGAGED:
            raise SpendCapEngagedError(f"global spend cap engaged for scope {self._scope!r}")

    async def is_engaged(self) -> bool:
        """Return whether calls are refused (unreadable counts as engaged).

        Returns:
            ``True`` unless the flag is readable and clear.
        """
        if self._durable_pending is not None:
            return True
        try:
            return await self._read_state() == ENGAGED
        except SpendFlagUnavailableError:
            return True

    async def _durable_recorded(self) -> bool:
        """Retry a pending durable engage; ``False`` while it still has not landed."""
        if self._durable_pending is None:
            return True
        reason, actor = self._durable_pending
        try:
            await self._write_durable(engaged=True, reason=reason, actor=actor)
        except DB_ERRORS as exc:
            logger.critical("spend_cap.durable_engage_still_pending", scope=self._scope, error=repr(exc))
            return False
        self._durable_pending = None
        logger.warning("spend_cap.durable_engage_recorded", scope=self._scope, reason=reason, actor=actor)
        return True

    async def evaluate(self) -> Decimal:
        """Sum this month's ledger and engage the flag if spend has reached the cap.

        Never clears the flag.

        Returns:
            The month's total spend.
        """
        total = await self.month_to_date()
        if total >= self._cap and not await self.is_engaged():
            await self.engage(reason=f"month spend ${total} >= cap ${self._cap}", actor="spend-cap-evaluator")
        return total

    async def engage(self, *, reason: str, actor: str) -> tuple[str, ...]:
        """Set the flag: Redis first, then the durable row and event.

        A failed write is logged and reported, not raised (the gateway engages mid-call):
        the other write is still attempted.

        Args:
            reason: Why the flag was set.
            actor: Who or what set it.

        Returns:
            The writes that failed, such as ``"redis (ReadOnlyError)"`` or
            ``"postgres (TimeoutError)"``; empty when both landed.
        """
        failures: list[str] = []
        try:
            await self._redis.set(self._key, ENGAGED)
        except RedisError as exc:
            # Readers that cannot reach Redis refuse anyway; the durable row still records it.
            logger.critical("spend_cap.redis_engage_failed", scope=self._scope, error=str(exc))
            failures.append(f"redis ({type(exc).__name__})")
        try:
            await self._write_durable(engaged=True, reason=reason, actor=actor)
        except DB_ERRORS as exc:
            logger.critical("spend_cap.durable_engage_failed", scope=self._scope, error=repr(exc))
            failures.append(f"postgres ({type(exc).__name__})")
            self._durable_pending = (reason, actor)
        else:
            self._durable_pending = None
        logger.critical("spend_cap.engaged", scope=self._scope, reason=reason, actor=actor)
        return tuple(failures)

    async def clear(self, *, operator: str, reason: str) -> None:
        """Clear the flag: durable row first, Redis last. Operator only.

        Args:
            operator: The named human clearing it.
            reason: Why it is safe to resume.

        Raises:
            OperatorRequiredError: ``operator`` or ``reason`` is blank.
        """
        if not operator.strip() or not reason.strip():
            raise OperatorRequiredError("clearing the spend cap needs a named operator and a reason")
        await self._write_durable(engaged=False, reason=reason, actor=operator)
        self._durable_pending = None
        await self._redis.set(self._key, CLEAR)
        logger.warning("spend_cap.cleared", scope=self._scope, operator=operator, reason=reason)

    async def state(self) -> str:
        """Read the flag callers obey, without refusing: the read :meth:`check` makes.

        Returns:
            :data:`ENGAGED` or :data:`CLEAR`. An unknown stored value reads as engaged.

        Raises:
            SpendFlagUnavailableError: The flag could not be read.
        """
        return await self._read_state()

    async def durable_state(self) -> SpendFlagRecord | None:
        """Read the durable row.

        Returns:
            The row, or ``None`` if the flag has never been set for this scope.
        """
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT engaged, reason, changed_by, changed_at FROM spend_cap_flags WHERE scope = $1",
                self._scope,
                timeout=self._timeout,
            )
        if row is None:
            return None
        return SpendFlagRecord(row["engaged"], row["reason"], row["changed_by"], row["changed_at"])

    async def month_to_date(self) -> Decimal:
        """Sum this month's ledger. Unlike :meth:`evaluate`, never engages the flag.

        Returns:
            The month's total spend.
        """
        return await self._ledger.month_total(self._clock.now())

    async def month_position(self) -> MonthPosition:
        """Read this month's running totals: settled spend, and attempts still reserved.

        Returns:
            Spent and in-flight totals.
        """
        return await self._ledger.month_position(self._clock.now())

    async def record_refused_clear(self, *, operator: str, reason: str, cause: str) -> bool:
        """Append a ``clear_refused`` event. Best effort: the refusal stands either way.

        Args:
            operator: Who tried (a blank name is recorded as ``-``).
            reason: The reason they gave (a blank one is recorded as ``-``).
            cause: Why the clear was refused.

        Returns:
            ``True`` if the event was written, ``False`` if the event log was unreachable.
        """
        recorded_reason = f"{cause} (stated reason: {reason.strip() or '-'})"
        try:
            async with self._db.acquire() as conn:
                await self._event(conn, CLEAR_REFUSED, actor=operator.strip() or "-", reason=recorded_reason)
        except DB_ERRORS as exc:
            logger.critical("spend_cap.refused_clear_unaudited", scope=self._scope, error=repr(exc))
            return False
        logger.warning("spend_cap.clear_refused", scope=self._scope, operator=operator, cause=cause)
        return True

    async def _read_state(self) -> str:
        try:
            raw = await self._redis.get(self._key)
        except RedisError as exc:
            logger.critical("spend_cap.unreadable_refusing", scope=self._scope, error=str(exc))
            raise SpendFlagUnavailableError("spend flag unreadable (Redis)") from exc
        if raw is None:
            return await self._rehydrate()
        if raw == CLEAR:
            return CLEAR
        # ENGAGED, or anything unexpected: refuse.
        return ENGAGED

    async def _rehydrate(self) -> str:
        try:
            async with self._db.acquire() as conn:
                engaged = await conn.fetchval(
                    "SELECT engaged FROM spend_cap_flags WHERE scope = $1", self._scope, timeout=self._timeout
                )
        except DB_ERRORS as exc:
            logger.critical("spend_cap.durable_unreadable_refusing", scope=self._scope, error=repr(exc))
            raise SpendFlagUnavailableError("spend flag missing in Redis and unreadable in Postgres") from exc
        state = ENGAGED if engaged else CLEAR
        try:
            await self._redis.set(self._key, state, nx=True)
        except RedisError as exc:
            raise SpendFlagUnavailableError("spend flag could not be restored to Redis") from exc
        return state

    async def _write_durable(self, *, engaged: bool, reason: str, actor: str) -> None:
        async with self._db.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO spend_cap_flags (scope, engaged, reason, changed_by, changed_at)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (scope) DO UPDATE
                SET engaged = EXCLUDED.engaged, reason = EXCLUDED.reason,
                    changed_by = EXCLUDED.changed_by, changed_at = EXCLUDED.changed_at
                """,
                self._scope,
                engaged,
                reason,
                actor,
                self._clock.now(),
                timeout=self._timeout,
            )
            await self._event(conn, "engage" if engaged else "clear", actor=actor, reason=reason)

    async def _event(self, conn: asyncpg.Connection, action: str, *, actor: str, reason: str) -> None:
        await conn.execute(
            """
            INSERT INTO spend_cap_events (scope, action, actor, reason, at)
            VALUES ($1, $2, $3, $4, $5)
            """,
            self._scope,
            action,
            actor,
            reason,
            self._clock.now(),
            timeout=self._timeout,
        )
