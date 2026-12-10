"""Kill switch: write order, fail-closed reads, and an audited confirmation phrase."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg
import pytest
import redis.asyncio as aioredis
from structlog.testing import capture_logs

from failclosed.core.clock import ManualClock
from failclosed.core.db import SingleConnectionSource
from failclosed.core.settings import Settings
from failclosed.rails.kill_switch import (
    KillMode,
    KillSwitch,
    KillSwitchConfirmationError,
    KillSwitchEngagedError,
    KillSwitchWriteError,
    parse_mode,
)

PHRASE = "resume trading: I have checked the cause"


class RecordingRedis:
    """Delegates to real Redis and records the order of writes."""

    def __init__(self, inner: aioredis.Redis, log: list[str]) -> None:
        self._inner = inner
        self._log = log

    async def get(self, key: str) -> str | None:
        return await self._inner.get(key)

    async def set(self, key: str, value: str, **kwargs: object) -> object:
        self._log.append(f"redis:{value}")
        return await self._inner.set(key, value, **kwargs)  # type: ignore[arg-type]


class RecordingSource:
    """Delegates to the test connection and records when the durable write starts."""

    def __init__(self, inner: SingleConnectionSource, log: list[str]) -> None:
        self._inner = inner
        self._log = log

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        self._log.append("postgres")
        async with self._inner.acquire() as conn:
            yield conn


class BrokenSource:
    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        raise OSError("postgres down")
        yield  # pragma: no cover


def switch(db: object, client: object, prefix: str, clock: ManualClock) -> KillSwitch:
    return KillSwitch(db, client, confirmation_phrase=PHRASE, timeout_s=5, key_prefix=prefix, clock=clock)  # type: ignore[arg-type]


async def test_engage_writes_redis_then_postgres_and_clear_writes_postgres_then_redis(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    log: list[str] = []
    ks = switch(RecordingSource(db, log), RecordingRedis(redis, log), key_prefix, clock)
    await ks.engage(KillMode.HALT, reason="drill", actor="ops-oncall")
    assert log == ["redis:HALT", "postgres"]
    log.clear()
    await ks.clear(confirmation=PHRASE, actor="ops-oncall", reason="drill over")
    assert log == ["postgres", "redis:CLEAR"]
    assert await ks.mode() is KillMode.CLEAR


async def test_engaged_switch_refuses(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    ks = switch(db, redis, key_prefix, clock)
    await ks.refuse_while_engaged()
    await ks.engage(KillMode.PAUSE, reason="investigating", actor="ops-oncall")
    with pytest.raises(KillSwitchEngagedError) as info:
        await ks.refuse_while_engaged()
    assert info.value.mode is KillMode.PAUSE


async def test_redis_outage_reads_as_engaged(
    db: SingleConnectionSource, dead_redis: aioredis.Redis, clock: ManualClock
) -> None:
    ks = switch(db, dead_redis, "x", clock)
    assert await ks.mode() is KillMode.HALT
    with pytest.raises(KillSwitchEngagedError):
        await ks.refuse_while_engaged()


@pytest.mark.parametrize("raw", ["clear", "HALTED", "", " CLEAR", "RESUME"])
async def test_unknown_state_reads_as_halt(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock, raw: str
) -> None:
    await redis.set(f"{key_prefix}:killswitch:global", raw)
    assert await switch(db, redis, key_prefix, clock).mode() is KillMode.HALT
    assert parse_mode(None) is KillMode.HALT
    assert parse_mode(b"CLEAR") is KillMode.HALT


async def test_missing_redis_key_falls_back_to_the_durable_row(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    ks = switch(db, redis, key_prefix, clock)
    await ks.engage(KillMode.HALT, reason="drill", actor="ops-oncall")
    await redis.delete(f"{key_prefix}:killswitch:global")
    assert await ks.mode() is KillMode.HALT
    unknown_scope = KillSwitch(
        db, redis, confirmation_phrase=PHRASE, timeout_s=5, scope="never-written", key_prefix=key_prefix
    )
    assert await unknown_scope.mode() is KillMode.HALT, "no durable row at all reads as HALT"
    assert await switch(BrokenSource(), redis, f"{key_prefix}:b", clock).mode() is KillMode.HALT


async def test_wrong_phrase_is_refused_and_audited(
    db: SingleConnectionSource,
    db_conn: asyncpg.Connection,
    redis: aioredis.Redis,
    key_prefix: str,
    clock: ManualClock,
) -> None:
    ks = switch(db, redis, key_prefix, clock)
    before = await db_conn.fetchval("SELECT coalesce(max(id), 0) FROM kill_switch_events")
    await ks.engage(KillMode.HALT, reason="drill", actor="ops-oncall")
    # "\udcff" is how undecodable input reads (surrogateescape): a wrong phrase, not a crash.
    attempts = ((PHRASE.upper(), "ops", "x"), (PHRASE, "", "x"), (PHRASE, "ops", " "), ("\udcff", "ops", "x"))
    for phrase, actor, reason in attempts:
        with pytest.raises(KillSwitchConfirmationError):
            await ks.clear(confirmation=phrase, actor=actor, reason=reason)
    assert await ks.mode() is KillMode.HALT
    rows = await db_conn.fetch("SELECT action FROM kill_switch_events WHERE id > $1 ORDER BY id", before)
    actions = [r["action"] for r in rows]
    assert actions == ["engage", "clear_refused", "clear_refused", "clear_refused", "clear_refused"]


async def test_clear_that_cannot_be_recorded_leaves_the_switch_engaged(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    await switch(db, redis, key_prefix, clock).engage(KillMode.HALT, reason="drill", actor="ops-oncall")
    with pytest.raises(KillSwitchWriteError):
        await switch(BrokenSource(), redis, key_prefix, clock).clear(
            confirmation=PHRASE, actor="ops", reason="x"
        )
    assert await switch(db, redis, key_prefix, clock).mode() is KillMode.HALT


async def test_engage_reports_a_partial_write_but_still_refuses(
    redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    ks = switch(BrokenSource(), redis, key_prefix, clock)
    with pytest.raises(KillSwitchWriteError, match="postgres"):
        await ks.engage(KillMode.HALT, reason="drill", actor="ops-oncall")
    assert await ks.mode() is KillMode.HALT


async def test_engage_whose_redis_write_failed_still_refuses_readers_that_see_clear(
    db: SingleConnectionSource,
    redis: aioredis.Redis,
    dead_redis: aioredis.Redis,
    key_prefix: str,
    clock: ManualClock,
) -> None:
    server = switch(db, redis, key_prefix, clock)
    await redis.set(f"{key_prefix}:killswitch:global", "CLEAR")
    assert await server.mode() is KillMode.CLEAR
    # The operator cannot reach Redis; servers still can, and Redis still says CLEAR.
    operator = switch(db, dead_redis, key_prefix, clock)
    with pytest.raises(KillSwitchWriteError, match="redis"):
        await operator.engage(KillMode.HALT, reason="partitioned operator", actor="ops-oncall")
    assert await redis.get(f"{key_prefix}:killswitch:global") == "CLEAR"
    assert await server.mode() is KillMode.HALT, "the durable HALT wins over a stale CLEAR"
    with pytest.raises(KillSwitchEngagedError):
        await server.refuse_while_engaged()
    await switch(db, redis, key_prefix, clock).clear(confirmation=PHRASE, actor="ops-oncall", reason="healed")
    assert await server.mode() is KillMode.CLEAR


async def test_a_clear_in_redis_needs_a_readable_durable_row(
    redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    await redis.set(f"{key_prefix}:killswitch:global", "CLEAR")
    assert await switch(BrokenSource(), redis, key_prefix, clock).mode() is KillMode.HALT


async def test_a_switch_from_settings_reads_the_key_the_cli_and_the_server_write(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    settings = Settings(
        redis_key_prefix=key_prefix, kill_switch_confirmation=PHRASE, db_statement_timeout_s=2
    )
    operator = switch(db, redis, key_prefix, clock)  # what failclosed-kill-switch builds
    await operator.engage(KillMode.HALT, reason="agent looping", actor="ops@example.com")
    own = KillSwitch.from_settings(settings, db, redis, clock=clock)
    assert own.redis_key == f"{key_prefix}:killswitch:global"
    with capture_logs() as logs, pytest.raises(KillSwitchEngagedError):
        await own.refuse_while_engaged()
    assert logs == [], "read straight from Redis: no stale key, no fallback to Postgres"
    state = await own.durable_state()
    assert state is not None
    assert (state.mode, state.changed_by, state.changed_at) == (KillMode.HALT, "ops@example.com", clock.now())
    await own.clear(confirmation=PHRASE, actor="ops@example.com", reason="loop fixed")
    await operator.refuse_while_engaged()
