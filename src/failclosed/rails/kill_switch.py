"""A fail-closed kill switch: CLEAR, PAUSE or HALT, held in Redis and Postgres.

Rules, each one a refusal by default:

* Any value other than exactly ``CLEAR``, ``PAUSE`` or ``HALT`` reads as HALT.
* Redis unreadable reads as HALT. A missing Redis key falls back to the durable row; a
  missing or unreadable durable row reads as HALT.
* A CLEAR in Redis is confirmed against the durable row on every read, and the durable
  mode wins: an engage whose Redis write failed still refuses everywhere. PAUSE or HALT
  in Redis refuses at once, without touching Postgres.
* Engaging writes Redis FIRST (every reader refuses at once), then the durable row and
  an event.
* Clearing writes the durable row FIRST and Redis LAST, so callers resume only after the
  operator's action is on record. It needs the configured confirmation phrase; every
  attempt, refused or not, is written to the event log.

The switch is operator-controlled. It is not exposed as an MCP tool: an agent can be
stopped by the switch but can never clear it.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

import asyncpg
import redis.asyncio as aioredis
import structlog
from redis.exceptions import RedisError

from failclosed.core.clock import Clock, SystemClock
from failclosed.core.db import DB_ERRORS, ConnectionSource
from failclosed.core.settings import Settings

logger = structlog.get_logger(__name__)


class KillMode(StrEnum):
    """Switch modes. Anything that is not CLEAR refuses."""

    CLEAR = "CLEAR"
    PAUSE = "PAUSE"
    HALT = "HALT"


def parse_mode(raw: object) -> KillMode:
    """Read a stored mode; anything unrecognised is HALT.

    Args:
        raw: The stored value.

    Returns:
        The mode. Only the exact strings ``CLEAR``, ``PAUSE`` and ``HALT`` are recognised.
    """
    if type(raw) is str:
        for mode in KillMode:
            if raw == mode.value:
                return mode
    return KillMode.HALT


class KillSwitchEngagedError(Exception):
    """A call was refused because the switch is not CLEAR."""

    def __init__(self, mode: KillMode) -> None:
        """Record the mode that refused the call.

        Args:
            mode: PAUSE or HALT.
        """
        super().__init__(f"kill switch is {mode.value}")
        self.mode = mode


class KillSwitchConfirmationError(PermissionError):
    """The confirmation phrase was wrong, or the operator or reason was blank."""


class KillSwitchWriteError(RuntimeError):
    """A write to the switch did not fully land. The switch stays (or reads as) engaged."""


@dataclass(frozen=True)
class SwitchState:
    """The durable record of the switch."""

    mode: KillMode
    reason: str
    changed_by: str
    changed_at: datetime | None = None


class KillSwitch:
    """The switch for one scope."""

    def __init__(
        self,
        db: ConnectionSource,
        redis: aioredis.Redis,
        *,
        confirmation_phrase: str,
        timeout_s: float,
        scope: str = "global",
        key_prefix: str = "failclosed",
        clock: Clock | None = None,
    ) -> None:
        """Create the switch.

        Args:
            db: Connection source for the durable row.
            redis: Redis client (configured with timeouts).
            confirmation_phrase: The exact phrase an operator must type to clear.
            timeout_s: Statement timeout.
            scope: Switch scope.
            key_prefix: Redis key namespace.
            clock: Time source.

        Raises:
            ValueError: The confirmation phrase is blank.
        """
        if not confirmation_phrase.strip():
            raise ValueError("a kill switch needs a non-blank confirmation phrase")
        self._db = db
        self._redis = redis
        self._phrase = confirmation_phrase
        self._timeout = timeout_s
        self._scope = scope
        self._key = f"{key_prefix}:killswitch:{scope}"
        self._clock = clock or SystemClock()

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        db: ConnectionSource,
        redis: aioredis.Redis,
        *,
        scope: str = "global",
        clock: Clock | None = None,
    ) -> KillSwitch:
        """Create the switch the services and the CLI address for these settings.

        The confirmation phrase, the statement timeout and the Redis key prefix come from
        ``settings``, so the switch reads the same key as ``failclosed-kill-switch`` and
        the MCP server of the same deployment.

        Args:
            settings: Process settings (``FAILCLOSED_*``).
            db: Connection source for the durable row.
            redis: Redis client (configured with timeouts).
            scope: Switch scope; ``global`` is the one the CLI and the MCP server use.
            clock: Time source.

        Returns:
            The switch.
        """
        return cls(
            db,
            redis,
            confirmation_phrase=settings.kill_switch_confirmation,
            timeout_s=settings.db_statement_timeout_s,
            scope=scope,
            key_prefix=settings.redis_key_prefix,
            clock=clock,
        )

    @property
    def redis_key(self) -> str:
        """The Redis key that holds the fast copy of the mode."""
        return self._key

    async def mode(self) -> KillMode:
        """Current mode. Never raises: anything unreadable is HALT.

        Returns:
            The mode callers must obey.
        """
        try:
            raw = await self._redis.get(self._key)
        except (RedisError, ValueError) as exc:  # ValueError: a value that does not decode
            logger.critical("kill_switch.redis_unreadable", scope=self._scope, error=type(exc).__name__)
            return KillMode.HALT
        if raw is None:
            return await self._rehydrate()
        live = parse_mode(raw)
        if live is not KillMode.CLEAR:
            return live
        try:
            state = await self.durable_state()
        except DB_ERRORS as exc:
            logger.critical("kill_switch.durable_unreadable", scope=self._scope, error=str(exc))
            return KillMode.HALT
        durable = KillMode.HALT if state is None else state.mode
        if durable is not KillMode.CLEAR:
            # Not repaired from here: a reader rewriting Redis could race an operator's clear
            # and leave the switch stuck. The operator's next engage or clear rewrites it.
            logger.critical("kill_switch.redis_stale", scope=self._scope, durable=durable.value)
        return durable

    async def refuse_while_engaged(self) -> None:
        """Raise unless the switch is readable and CLEAR.

        Raises:
            KillSwitchEngagedError: The switch is PAUSE or HALT (or unreadable).
        """
        mode = await self.mode()
        if mode is not KillMode.CLEAR:
            raise KillSwitchEngagedError(mode)

    async def engage(self, mode: KillMode, *, reason: str, actor: str) -> None:
        """Engage PAUSE or HALT: Redis first, then the durable row and event.

        Args:
            mode: PAUSE or HALT.
            reason: Why.
            actor: Who.

        Raises:
            ValueError: ``mode`` is CLEAR (use :meth:`clear`).
            KillSwitchWriteError: Either write failed. The other write was still attempted.
        """
        if mode is KillMode.CLEAR:
            raise ValueError("engage takes PAUSE or HALT; clearing goes through clear()")
        failures: list[str] = []
        try:
            await self._redis.set(self._key, mode.value)
        except RedisError as exc:
            # Readers that cannot reach Redis read HALT; readers that still see CLEAR
            # there confirm it against the durable row written next, and refuse.
            failures.append(f"redis: {exc}")
        try:
            await self._write_durable(mode, action="engage", reason=reason, actor=actor)
        except DB_ERRORS as exc:
            failures.append(f"postgres: {exc}")
        logger.critical("kill_switch.engaged", scope=self._scope, mode=mode.value, actor=actor, reason=reason)
        if failures:
            raise KillSwitchWriteError(f"engage {mode.value} partly failed: {'; '.join(failures)}")

    async def clear(self, *, confirmation: str, actor: str, reason: str) -> None:
        """Clear the switch: durable row first, Redis last. Needs the confirmation phrase.

        Args:
            confirmation: Must equal the configured phrase exactly.
            actor: The named operator.
            reason: Why it is safe to resume.

        Raises:
            KillSwitchConfirmationError: Wrong phrase, or blank operator or reason. Audited.
            KillSwitchWriteError: A write failed; the switch still reads as engaged.
        """
        # surrogatepass: a phrase holding undecodable input is a wrong phrase, audited, not a crash.
        phrase_ok = hmac.compare_digest(
            confirmation.encode("utf-8", "surrogatepass"), self._phrase.encode("utf-8", "surrogatepass")
        )
        if not (phrase_ok and actor.strip() and reason.strip()):
            await self._audit_refused_clear(actor=actor, reason=reason)
            raise KillSwitchConfirmationError(
                "clearing needs the exact confirmation phrase, an operator and a reason"
            )
        try:
            await self._write_durable(KillMode.CLEAR, action="clear", reason=reason, actor=actor)
        except DB_ERRORS as exc:
            raise KillSwitchWriteError(f"clear not recorded; switch left engaged: {exc}") from exc
        try:
            await self._redis.set(self._key, KillMode.CLEAR.value)
        except RedisError as exc:
            raise KillSwitchWriteError(
                f"clear recorded but Redis not updated; reads stay HALT: {exc}"
            ) from exc
        logger.warning("kill_switch.cleared", scope=self._scope, actor=actor, reason=reason)

    async def durable_state(self) -> SwitchState | None:
        """Read the durable row.

        Returns:
            The row, or ``None`` if the scope has none.
        """
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT mode, reason, changed_by, changed_at FROM kill_switch_state WHERE scope = $1",
                self._scope,
                timeout=self._timeout,
            )
        if row is None:
            return None
        return SwitchState(parse_mode(row["mode"]), row["reason"], row["changed_by"], row["changed_at"])

    async def _rehydrate(self) -> KillMode:
        try:
            state = await self.durable_state()
        except DB_ERRORS as exc:
            logger.critical("kill_switch.durable_unreadable", scope=self._scope, error=str(exc))
            return KillMode.HALT
        mode = KillMode.HALT if state is None else state.mode
        try:
            await self._redis.set(self._key, mode.value, nx=True)
        except RedisError as exc:
            logger.critical("kill_switch.redis_restore_failed", scope=self._scope, error=str(exc))
            return KillMode.HALT
        return mode

    async def _write_durable(self, mode: KillMode, *, action: str, reason: str, actor: str) -> None:
        now = self._clock.now()
        async with self._db.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO kill_switch_state (scope, mode, reason, changed_by, changed_at)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (scope) DO UPDATE
                SET mode = EXCLUDED.mode, reason = EXCLUDED.reason,
                    changed_by = EXCLUDED.changed_by, changed_at = EXCLUDED.changed_at
                """,
                self._scope,
                mode.value,
                reason,
                actor,
                now,
                timeout=self._timeout,
            )
            await self._event(conn, action, mode=mode, actor=actor, reason=reason)

    async def _audit_refused_clear(self, *, actor: str, reason: str) -> None:
        mode = await self.mode()
        try:
            async with self._db.acquire() as conn:
                await self._event(conn, "clear_refused", mode=mode, actor=actor or "-", reason=reason or "-")
        except DB_ERRORS as exc:
            logger.critical("kill_switch.refused_clear_unaudited", scope=self._scope, error=str(exc))
        logger.warning("kill_switch.clear_refused", scope=self._scope, actor=actor)

    async def _event(
        self, conn: asyncpg.Connection, action: str, *, mode: KillMode, actor: str, reason: str
    ) -> None:
        await conn.execute(
            "INSERT INTO kill_switch_events (scope, action, mode, actor, reason, at)"
            " VALUES ($1, $2, $3, $4, $5, $6)",
            self._scope,
            action,
            mode.value,
            actor,
            reason,
            self._clock.now(),
            timeout=self._timeout,
        )
