"""Global spend cap: sum the durable ledger, set a kill flag, refuse every call while it is set.

The flag lives in two places:

* Redis, read on every call (fast path). Engaging writes Redis FIRST so the refusal
  takes effect everywhere at once.
* Postgres (``spend_cap_flags`` plus an append-only ``spend_cap_events`` log), the durable
  record. If Redis loses the key (flush, restart, failover), the next read falls back to
  the durable row, so losing Redis cannot silently clear the flag.

Only an operator clears it. :meth:`evaluate` can engage the flag but never clears it,
even when spend falls back under the cap (for example after a month rollover). Clearing
writes the durable row first and Redis last, so the system resumes only after the
operator's action is on record.

Unreadable state refuses: a Redis error, a durable-read error, or an unknown flag value.
"""

from __future__ import annotations

from decimal import Decimal

import redis.asyncio as aioredis
import structlog
from redis.exceptions import RedisError

from failclosed.core.clock import Clock, SystemClock
from failclosed.core.db import DB_ERRORS, ConnectionSource
from failclosed.core.decimal_money import to_non_negative_money
from failclosed.llm.errors import SpendCapEngagedError, SpendFlagUnavailableError
from failclosed.llm.ledger import CostLedger

logger = structlog.get_logger(__name__)

ENGAGED = "engaged"
CLEAR = "clear"


class OperatorRequiredError(PermissionError):
    """Clearing the spend flag needs a named operator and a reason."""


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

    @property
    def cap_usd(self) -> Decimal:
        """The configured cap."""
        return self._cap

    async def check(self) -> None:
        """Refuse if the flag is engaged or cannot be read.

        Raises:
            SpendCapEngagedError: The flag is set.
            SpendFlagUnavailableError: The flag could not be read.
        """
        state = await self._read_state()
        if state == ENGAGED:
            raise SpendCapEngagedError(f"global spend cap engaged for scope {self._scope!r}")

    async def is_engaged(self) -> bool:
        """Return whether calls are refused (unreadable counts as engaged).

        Returns:
            ``True`` unless the flag is readable and clear.
        """
        try:
            return await self._read_state() == ENGAGED
        except SpendFlagUnavailableError:
            return True

    async def evaluate(self) -> Decimal:
        """Sum this month's ledger and engage the flag if spend has reached the cap.

        Never clears the flag.

        Returns:
            The month's total spend.
        """
        total = await self._ledger.month_total(self._clock.now())
        if total >= self._cap and not await self.is_engaged():
            await self.engage(reason=f"month spend ${total} >= cap ${self._cap}", actor="spend-cap-evaluator")
        return total

    async def engage(self, *, reason: str, actor: str) -> None:
        """Set the flag: Redis first, then the durable row and event.

        A durable-write failure is logged, not raised: Redis already refuses calls.

        Args:
            reason: Why the flag was set.
            actor: Who or what set it.
        """
        try:
            await self._redis.set(self._key, ENGAGED)
        except RedisError as exc:
            # Readers that cannot reach Redis refuse anyway; the durable row still records it.
            logger.critical("spend_cap.redis_engage_failed", scope=self._scope, error=str(exc))
        try:
            await self._write_durable(engaged=True, reason=reason, actor=actor)
        except DB_ERRORS as exc:
            logger.critical("spend_cap.durable_engage_failed", scope=self._scope, error=str(exc))
        logger.critical("spend_cap.engaged", scope=self._scope, reason=reason, actor=actor)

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
        await self._redis.set(self._key, CLEAR)
        logger.warning("spend_cap.cleared", scope=self._scope, operator=operator, reason=reason)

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
            logger.critical("spend_cap.durable_unreadable_refusing", scope=self._scope, error=str(exc))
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
            await conn.execute(
                """
                INSERT INTO spend_cap_events (scope, action, actor, reason, at)
                VALUES ($1, $2, $3, $4, $5)
                """,
                self._scope,
                "engage" if engaged else "clear",
                actor,
                reason,
                self._clock.now(),
                timeout=self._timeout,
            )
