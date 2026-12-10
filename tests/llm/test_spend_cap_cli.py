"""``failclosed-spend-cap`` against the real database and Redis.

The command runs in a worker thread (it calls ``asyncio.run`` itself) while each test's
own event loop holds connections, locks and the gateway under test. Every test sets
``FAILCLOSED_REDIS_KEY_PREFIX`` to its own namespace, so the command must honour it.
"""

from __future__ import annotations

import asyncio
import io
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import asyncpg
import httpx
import pytest
import redis.asyncio as aioredis
import structlog
from redis.exceptions import ReadOnlyError

from demo.llm_stack import MODELS, TIERS, demo_blocks
from demo.serve_gateway import build_app
from failclosed.cli import spend_cap as cli
from failclosed.core.db import SingleConnectionSource
from failclosed.core.settings import Settings
from failclosed.llm.ledger import CostLedger, LedgerEntry, LedgerState
from failclosed.llm.providers.fake import FakeProvider
from failclosed.llm.spend_cap import SpendCapGuard
from failclosed.llm.stack import create_gateway
from failclosed.llm.types import Usage
from tests.conftest import CONNECT_TIMEOUT_S, DATABASE_URL, DEAD_REDIS_URL, REDIS_URL

PHRASE = "resume: the drill budget was reviewed"
ROOMY_CAP = "1000000"  # illustrative, not production: far above anything a test spends
DEAD_DATABASE_URL = "postgresql://nobody:nothing@localhost:1/none"
ENGAGE_DRILL = ["engage", "--reason", "drill", "--actor", "ops-oncall"]


@pytest.fixture(autouse=True)
def default_logging() -> Iterator[None]:
    yield
    structlog.reset_defaults()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, key_prefix: str) -> None:
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", DATABASE_URL)
    monkeypatch.setenv("FAILCLOSED_REDIS_URL", REDIS_URL)
    monkeypatch.setenv("FAILCLOSED_REDIS_KEY_PREFIX", key_prefix)
    monkeypatch.setenv("FAILCLOSED_SPEND_CAP_CONFIRMATION", PHRASE)
    monkeypatch.setenv("FAILCLOSED_GLOBAL_MONTHLY_CAP_USD", ROOMY_CAP)
    monkeypatch.setenv("FAILCLOSED_DB_CONNECT_TIMEOUT_S", "0.5")
    monkeypatch.setenv("FAILCLOSED_REDIS_CONNECT_TIMEOUT_S", "0.5")


async def _connect() -> asyncpg.Connection:
    return await asyncpg.connect(DATABASE_URL, timeout=CONNECT_TIMEOUT_S)


def _client() -> aioredis.Redis:
    return aioredis.Redis.from_url(REDIS_URL, socket_timeout=1, decode_responses=True)


@dataclass(frozen=True)
class Flag:
    """A spend flag: its durable scope and the Redis key the command and gateway share."""

    scope: str
    key: str


async def _forget(flag: Flag, *, events_after: int = 0) -> None:
    conn = await _connect()
    redis = _client()
    try:
        await conn.execute(
            "DELETE FROM spend_cap_events WHERE scope = $1 AND id > $2", flag.scope, events_after
        )
        await conn.execute("DELETE FROM spend_cap_flags WHERE scope = $1", flag.scope)
        await redis.delete(flag.key)
    finally:
        await redis.aclose()
        await conn.close(timeout=CONNECT_TIMEOUT_S)


@pytest.fixture
async def flag(env: None, key_prefix: str) -> AsyncIterator[Flag]:
    """A spend flag of its own, deleted afterwards (the command commits its writes)."""
    scope = f"cli-{uuid.uuid4().hex[:8]}"
    created = Flag(scope, f"{key_prefix}:spendcap:{scope}")
    yield created
    await _forget(created)


async def _events(scope: str) -> list[tuple[str, str, str]]:
    conn = await _connect()
    try:
        rows = await conn.fetch(
            "SELECT action, actor, reason FROM spend_cap_events WHERE scope = $1 ORDER BY id", scope
        )
    finally:
        await conn.close(timeout=CONNECT_TIMEOUT_S)
    return [(row["action"], row["actor"], row["reason"]) for row in rows]


async def _durable_engaged(scope: str) -> bool | None:
    conn = await _connect()
    try:
        engaged = await conn.fetchval("SELECT engaged FROM spend_cap_flags WHERE scope = $1", scope)
    finally:
        await conn.close(timeout=CONNECT_TIMEOUT_S)
    return None if engaged is None else bool(engaged)


async def _redis_flag(flag: Flag) -> str | None:
    redis = _client()
    try:
        value = await redis.get(flag.key)
    finally:
        await redis.aclose()
    return None if value is None else str(value)


async def _read_only_set(*_: object, **__: object) -> None:
    """Stand-in for ``Redis.set`` on a read-only replica: writes fail, reads still answer."""
    raise ReadOnlyError("You can't write against a read only replica.")


async def _month_total() -> Decimal:
    conn = await _connect()
    try:
        return await CostLedger(SingleConnectionSource(conn), timeout_s=5).month_total(datetime.now(UTC))
    finally:
        await conn.close(timeout=CONNECT_TIMEOUT_S)


@asynccontextmanager
async def _row_locked(scope: str) -> AsyncIterator[None]:
    """Hold the scope's durable row lock: the command's upserts time out, plain reads still answer."""
    conn = await _connect()
    try:
        await conn.execute(
            "INSERT INTO spend_cap_flags (scope, engaged, reason, changed_by, changed_at)"
            " VALUES ($1, false, 'seeded', 'test', now()) ON CONFLICT (scope) DO NOTHING",
            scope,
        )
        async with conn.transaction():
            await conn.execute("SELECT 1 FROM spend_cap_flags WHERE scope = $1 FOR UPDATE", scope)
            yield
    finally:
        await conn.close(timeout=CONNECT_TIMEOUT_S)


def _no_status_printed(out: str) -> bool:
    """Nothing on stdout but log lines: no status object, and no CLEAR anywhere."""
    return "CLEAR" not in out and not any(line.lstrip().startswith("{") for line in out.splitlines())


async def _cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    stdin: str | bytes = "",
) -> tuple[int, str, str]:
    raw = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
    code = await asyncio.to_thread(cli.main, argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


async def test_status_reports_clear_with_month_to_date_spend_and_cap(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = await _cli(monkeypatch, capsys, ["--scope", flag.scope, "--custom-scope", "status"])
    assert code == 0
    status = json.loads(out)
    assert (status["state"], status["effective"], status["durable"]) == ("CLEAR", "CLEAR", "CLEAR")
    assert (status["reason"], status["changed_by"], status["changed_at"]) == (None, None, None)
    assert Decimal(status["month_to_date_usd"]) == await _month_total()
    assert status["monthly_cap_usd"] == ROOMY_CAP
    assert status["at_or_over_cap"] is False
    assert err == ""


async def test_engage_stops_spending_and_status_says_who_why_and_when(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = datetime.now(UTC)
    engage = [
        "--scope",
        flag.scope,
        "--custom-scope",
        "engage",
        "--reason",
        "runaway agent loop",
        "--actor",
        "ops-oncall",
    ]
    code, out, _ = await _cli(monkeypatch, capsys, engage)
    assert code == 0
    assert f"spend cap engaged for scope {flag.scope!r} (Redis key {flag.key!r})" in out
    assert await _redis_flag(flag) == "engaged"

    code, out, err = await _cli(monkeypatch, capsys, ["--scope", flag.scope, "--custom-scope", "status"])
    assert code == 3
    status = json.loads(out)
    assert (status["state"], status["effective"], status["durable"]) == ("ENGAGED", "ENGAGED", "ENGAGED")
    assert (status["reason"], status["changed_by"]) == ("runaway agent loop", "ops-oncall")
    assert before <= datetime.fromisoformat(status["changed_at"]) <= datetime.now(UTC)
    assert status["at_or_over_cap"] is False
    assert status["redis_key"] == flag.key
    assert err == "", "Redis and the durable record agree and spend is under the cap"
    assert [event[:2] for event in await _events(flag.scope)] == [("engage", "ops-oncall")]


async def test_clear_needs_the_phrase_an_operator_and_a_reason_and_records_refusals(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--scope", flag.scope, "--custom-scope"]
    assert (await _cli(monkeypatch, capsys, [*base, *ENGAGE_DRILL]))[0] == 0
    clear = [*base, "clear", "--operator", "ops-oncall", "--reason", "drill over"]
    refused: list[tuple[list[str], str | bytes]] = [
        (clear, "yes\n"),
        (clear, PHRASE + " \n"),
        (clear, b"caf\xe9\n"),  # not UTF-8: a wrong phrase like any other, refused and recorded
        ([*base, "clear", "--operator", " ", "--reason", "drill over"], PHRASE + "\n"),
        ([*base, "clear", "--operator", "ops-oncall", "--reason", ""], PHRASE + "\n"),
    ]
    for argv, stdin in refused:
        code, out, err = await _cli(monkeypatch, capsys, argv, stdin=stdin)
        assert code == 1
        assert "refused: confirmation phrase, operator or reason missing or wrong" in err
        assert "(attempt recorded); nothing was changed" in err
        assert "cleared" not in out
    assert (await _cli(monkeypatch, capsys, [*base, "status"]))[0] == 3, "a refused clear changes nothing"
    assert await _redis_flag(flag) == "engaged"

    code, out, _ = await _cli(monkeypatch, capsys, clear, stdin=PHRASE + "\r\n")
    assert code == 0, "a line ending typed on Windows is not part of the phrase"
    assert f"spend cap cleared for scope {flag.scope!r}" in out
    code, out, _ = await _cli(monkeypatch, capsys, [*base, "status"])
    assert code == 0
    status = json.loads(out)
    assert (status["state"], status["reason"], status["changed_by"]) == ("CLEAR", "drill over", "ops-oncall")

    events = await _events(flag.scope)
    assert [event[:2] for event in events] == [
        ("engage", "ops-oncall"),
        ("clear_refused", "ops-oncall"),
        ("clear_refused", "ops-oncall"),
        ("clear_refused", "ops-oncall"),
        ("clear_refused", "-"),
        ("clear_refused", "ops-oncall"),
        ("clear", "ops-oncall"),
    ]
    assert (
        events[1][2] == "confirmation phrase, operator or reason missing or wrong (stated reason: drill over)"
    )
    assert events[5][2].endswith("(stated reason: -)")


async def test_clear_is_refused_while_spend_is_at_the_cap_until_the_cap_is_raised(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    request_id = f"cli-{uuid.uuid4().hex}"
    spend = Decimal("5.00")  # illustrative, not production
    cap = await _month_total() + spend  # exactly at the cap once the row below lands
    conn = await _connect()
    try:
        await CostLedger(SingleConnectionSource(conn), timeout_s=5).record(
            LedgerEntry(
                request_id,
                "provider-a",
                "model-large",
                "standard",
                Usage(input_tokens=1, output_tokens=1),
                spend,
                datetime.now(UTC),
            )
        )
        monkeypatch.setenv("FAILCLOSED_GLOBAL_MONTHLY_CAP_USD", str(cap))
        base = ["--scope", flag.scope, "--custom-scope"]
        engage = [
            *base,
            "engage",
            "--reason",
            "month spend reached the cap",
            "--actor",
            "spend-cap-evaluator",
        ]
        assert (await _cli(monkeypatch, capsys, engage))[0] == 0

        code, out, err = await _cli(monkeypatch, capsys, [*base, "status"])
        assert code == 3
        status = json.loads(out)
        assert Decimal(status["month_to_date_usd"]) == cap == Decimal(status["monthly_cap_usd"])
        assert status["at_or_over_cap"] is True
        assert "clear is refused until the cap is raised or the month rolls over" in err

        clear = [*base, "clear", "--operator", "ops-oncall", "--reason", "budget reviewed"]
        code, out, err = await _cli(monkeypatch, capsys, clear, stdin=PHRASE + "\n")
        assert code == 1
        assert f"month-to-date spend ${cap} is at or above the cap ${cap}" in err
        assert "no call would fit and the next request would engage the flag again" in err
        assert "FAILCLOSED_GLOBAL_MONTHLY_CAP_USD" in err
        assert "(attempt recorded); nothing was changed" in err
        assert "cleared" not in out
        assert await _redis_flag(flag) == "engaged"
        assert await _durable_engaged(flag.scope) is True

        # Raising the cap (for the services and this command alike) is the way through.
        monkeypatch.setenv("FAILCLOSED_GLOBAL_MONTHLY_CAP_USD", str(cap + Decimal("0.01")))
        code, out, _ = await _cli(monkeypatch, capsys, clear, stdin=PHRASE + "\n")
        assert code == 0
        assert f"(month-to-date ${cap} of ${cap + Decimal('0.01')})" in out
        assert await _redis_flag(flag) == "clear"
    finally:
        await conn.execute("DELETE FROM llm_cost_ledger WHERE request_id = $1", request_id)
        await conn.close(timeout=CONNECT_TIMEOUT_S)
    events = await _events(flag.scope)
    assert [event[0] for event in events] == ["engage", "clear_refused", "clear"]
    assert (
        events[1][2]
        == f"month-to-date spend ${cap} is at or above the cap ${cap} (stated reason: budget reviewed)"
    )


async def test_status_shows_spend_in_flight_and_says_when_it_fills_the_cap(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A row left reserved (its worker stopped mid-call) crowds out every call while the flag is CLEAR."""
    request_id = f"cli-{uuid.uuid4().hex}"
    held = Decimal("2.50000000")  # illustrative, not production; eight places, as the ledger keeps them
    conn = await _connect()
    try:
        ledger = CostLedger(SingleConnectionSource(conn), timeout_s=5)
        before = await ledger.month_position(datetime.now(UTC))
        await ledger.record(
            LedgerEntry(
                request_id,
                "provider-a",
                "model-large",
                "standard",
                Usage(input_tokens=1, output_tokens=1),
                held,
                datetime.now(UTC),
                state=LedgerState.RESERVED,
            )
        )
        # Settled spend alone is under the cap; with the reserved row nothing fits.
        monkeypatch.setenv("FAILCLOSED_GLOBAL_MONTHLY_CAP_USD", str(before.committed_usd + held))
        code, out, err = await _cli(monkeypatch, capsys, ["--scope", flag.scope, "--custom-scope", "status"])
        await conn.execute(
            "UPDATE llm_cost_ledger SET state = 'released', cost_usd = 0 WHERE request_id = $1", request_id
        )
        _, released, _ = await _cli(monkeypatch, capsys, ["--scope", flag.scope, "--custom-scope", "status"])
    finally:
        await conn.execute("DELETE FROM llm_cost_ledger WHERE request_id = $1", request_id)
        await conn.close(timeout=CONNECT_TIMEOUT_S)
    assert code == 0
    status = json.loads(out)
    assert (status["state"], status["at_or_over_cap"]) == ("CLEAR", False)
    assert Decimal(status["month_to_date_usd"]) == before.spent_usd
    assert Decimal(status["in_flight_usd"]) == before.reserved_usd + held
    assert f"attempts still reserved hold ${before.reserved_usd + held:f} at their worst case" in err
    assert "'Rows left reserved' in the README" in err
    in_flight = json.loads(released)["in_flight_usd"]
    assert Decimal(in_flight) == before.reserved_usd
    assert "E" not in in_flight, "plain decimal notation, even for a total that fell back to zero"


async def test_status_never_reads_clear_when_state_is_unreachable(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAILCLOSED_REDIS_URL", DEAD_REDIS_URL)
    code, out, err = await _cli(monkeypatch, capsys, ["--scope", flag.scope, "--custom-scope", "status"])
    assert code == 1
    assert _no_status_printed(out)
    assert "state unreachable (SpendFlagUnavailableError): nothing was changed" in err

    # Redis reads clear, but neither the durable record nor the spend can be read.
    monkeypatch.setenv("FAILCLOSED_REDIS_URL", REDIS_URL)
    redis = _client()
    try:
        await redis.set(flag.key, "clear")
    finally:
        await redis.aclose()
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", DEAD_DATABASE_URL)
    code, out, err = await _cli(monkeypatch, capsys, ["--scope", flag.scope, "--custom-scope", "status"])
    assert code == 1
    assert _no_status_printed(out)
    assert "nothing was changed" in err
    assert await _redis_flag(flag) == "clear"


async def test_engage_with_redis_down_is_reported_and_still_holds_through_the_durable_row(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAILCLOSED_REDIS_URL", DEAD_REDIS_URL)
    engage = [
        "--scope",
        flag.scope,
        "--custom-scope",
        "engage",
        "--reason",
        "redis drill",
        "--actor",
        "ops-oncall",
    ]
    code, out, err = await _cli(monkeypatch, capsys, engage)
    assert code == 1
    assert "write failed, flag may be partially set: redis (ConnectionError) not written" in err
    assert "spend cap engaged for scope" not in out
    assert await _durable_engaged(flag.scope) is True

    monkeypatch.setenv("FAILCLOSED_REDIS_URL", REDIS_URL)
    code, out, _ = await _cli(monkeypatch, capsys, ["--scope", flag.scope, "--custom-scope", "status"])
    assert code == 3, "Redis has no key, so the flag is restored from the durable row"
    assert json.loads(out)["effective"] == "ENGAGED"


async def test_engage_reports_a_durable_write_that_did_not_land(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("FAILCLOSED_DB_STATEMENT_TIMEOUT_S", "0.5")
    engage = [
        "--scope",
        flag.scope,
        "--custom-scope",
        "engage",
        "--reason",
        "lock drill",
        "--actor",
        "ops-oncall",
    ]
    async with _row_locked(flag.scope):
        code, out, err = await _cli(monkeypatch, capsys, engage)
    assert code == 1
    assert "write failed, flag may be partially set: postgres (TimeoutError) not written" in err
    assert "spend cap engaged for scope" not in out
    assert await _redis_flag(flag) == "engaged", "Redis was written first, so callers already refuse"

    code, out, err = await _cli(monkeypatch, capsys, ["--scope", flag.scope, "--custom-scope", "status"])
    assert code == 3
    status = json.loads(out)
    assert (status["state"], status["effective"], status["durable"]) == ("ENGAGED", "ENGAGED", "CLEAR")
    assert (
        "warning: Redis reads ENGAGED (callers obey it and refuse) but the durable record reads CLEAR" in err
    )


async def test_an_engage_whose_own_record_did_not_land_fails_even_over_an_older_engage(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The row already reads engaged (by the evaluator), but this operator's engage is not on record."""
    base = ["--scope", flag.scope, "--custom-scope"]
    evaluator = [*base, "engage", "--reason", "month spend reached the cap", "--actor", "spend-cap-evaluator"]
    assert (await _cli(monkeypatch, capsys, evaluator))[0] == 0
    monkeypatch.setenv("FAILCLOSED_DB_STATEMENT_TIMEOUT_S", "0.5")
    operator = [*base, "engage", "--reason", "runaway agent loop", "--actor", "ops-oncall"]
    async with _row_locked(flag.scope):
        code, out, err = await _cli(monkeypatch, capsys, operator)
    assert code == 1
    assert "write failed, flag may be partially set: postgres (TimeoutError) not written" in err
    assert "spend cap engaged for scope" not in out
    assert [event[:2] for event in await _events(flag.scope)] == [("engage", "spend-cap-evaluator")]


async def test_engage_against_a_read_only_redis_fails_and_status_says_callers_are_serving(
    flag: Flag,
    db: SingleConnectionSource,
    redis: aioredis.Redis,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Redis refuses writes but answers reads (a replica after a failover, or out of memory)."""
    base = ["--scope", flag.scope, "--custom-scope"]
    assert (await _cli(monkeypatch, capsys, [*base, "status"]))[0] == 0, "restores CLEAR into Redis"
    assert await _redis_flag(flag) == "clear"
    with monkeypatch.context() as patch:
        patch.setattr(aioredis.Redis, "set", _read_only_set)
        code, out, err = await _cli(monkeypatch, capsys, [*base, *ENGAGE_DRILL])
    assert code == 1
    assert "write failed, flag may be partially set: redis (ReadOnlyError) not written" in err
    assert "spend cap engaged for scope" not in out
    assert (await _redis_flag(flag), await _durable_engaged(flag.scope)) == ("clear", True)
    callers = SpendCapGuard(
        db,
        redis,
        CostLedger(db, timeout_s=5),
        monthly_cap_usd=Decimal(ROOMY_CAP),
        timeout_s=5,
        scope=flag.scope,
        key_prefix=Settings.from_env().redis_key_prefix,
    )
    await callers.check()  # the fast check obeys Redis; the ledger write reads the durable row

    code, out, err = await _cli(monkeypatch, capsys, [*base, "status"])
    assert code == 4
    status = json.loads(out)
    assert (status["state"], status["effective"], status["durable"]) == ("INCONSISTENT", "CLEAR", "ENGAGED")
    assert (status["reason"], status["changed_by"]) == ("drill", "ops-oncall")
    assert "warning: Redis reads CLEAR but the durable record reads ENGAGED: the gateway refuses" in err

    assert (await _cli(monkeypatch, capsys, [*base, *ENGAGE_DRILL]))[0] == 0, "Redis takes writes again"
    code, out, err = await _cli(monkeypatch, capsys, [*base, "status"])
    assert (code, json.loads(out)["state"], err) == (3, "ENGAGED", "")


async def test_a_clear_that_cannot_be_recorded_leaves_the_flag_engaged(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--scope", flag.scope, "--custom-scope"]
    assert (await _cli(monkeypatch, capsys, [*base, *ENGAGE_DRILL]))[0] == 0
    monkeypatch.setenv("FAILCLOSED_DB_STATEMENT_TIMEOUT_S", "0.5")
    clear = [*base, "clear", "--operator", "ops-oncall", "--reason", "drill over"]
    async with _row_locked(flag.scope):
        code, out, err = await _cli(monkeypatch, capsys, clear, stdin=PHRASE + "\n")
    assert code == 1
    assert "clear not recorded (TimeoutError): Redis was not touched" in err
    assert "spend cap cleared" not in out
    assert (await _redis_flag(flag), await _durable_engaged(flag.scope)) == ("engaged", True)
    assert [event[0] for event in await _events(flag.scope)] == ["engage"]


async def test_clear_with_postgres_down_changes_nothing(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--scope", flag.scope, "--custom-scope"]
    assert (await _cli(monkeypatch, capsys, [*base, *ENGAGE_DRILL]))[0] == 0
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", DEAD_DATABASE_URL)
    clear = [*base, "clear", "--operator", "ops-oncall", "--reason", "drill over"]
    code, _, err = await _cli(monkeypatch, capsys, clear, stdin=PHRASE + "\n")
    assert code == 1
    assert "state unreachable" in err
    assert "nothing was changed" in err
    code, _, err = await _cli(monkeypatch, capsys, clear, stdin="wrong\n")
    assert code == 1
    assert "attempt NOT recorded: the event log is unreachable" in err
    assert await _redis_flag(flag) == "engaged"
    assert [event[0] for event in await _events(flag.scope)] == ["engage"]


async def test_clear_with_redis_down_is_recorded_but_callers_still_refuse(
    flag: Flag, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["--scope", flag.scope, "--custom-scope"]
    assert (await _cli(monkeypatch, capsys, [*base, *ENGAGE_DRILL]))[0] == 0
    clear = [*base, "clear", "--operator", "ops-oncall", "--reason", "drill over"]
    monkeypatch.setenv("FAILCLOSED_REDIS_URL", DEAD_REDIS_URL)
    code, out, err = await _cli(monkeypatch, capsys, clear, stdin=PHRASE + "\n")
    assert code == 1
    assert "clear recorded, but Redis was not updated" in err
    assert "spend cap cleared" not in out

    monkeypatch.setenv("FAILCLOSED_REDIS_URL", REDIS_URL)
    code, out, err = await _cli(monkeypatch, capsys, [*base, "status"])
    assert code == 3, "callers obey Redis, which still reads engaged"
    status = json.loads(out)
    assert (status["state"], status["effective"], status["durable"]) == ("ENGAGED", "ENGAGED", "CLEAR")
    assert "warning" in err
    assert (await _cli(monkeypatch, capsys, clear, stdin=PHRASE + "\n"))[0] == 0
    assert (await _cli(monkeypatch, capsys, [*base, "status"]))[0] == 0


@pytest.mark.usefixtures("env")
async def test_a_cleared_flag_lets_the_gateway_service_serve_again(
    scratch_database: str,
    redis: aioredis.Redis,
    key_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With no ``--scope`` the command drives the flag the gateway service obeys.

    The gateway is the one the demo service runs (``create_gateway`` from settings). Both
    read ``FAILCLOSED_REDIS_KEY_PREFIX`` (this test's own, not the default), so the command
    reaching the gateway's flag proves they share the key.
    """
    monkeypatch.setenv("FAILCLOSED_DATABASE_URL", scratch_database)
    service_flag = Flag("global", f"{key_prefix}:spendcap:global")
    default_key = "failclosed:spendcap:global"
    untouched = await redis.get(default_key)
    service = await create_gateway(
        Settings.from_env(),
        providers=[FakeProvider("provider-a"), FakeProvider("provider-b")],
        models=MODELS,
        tiers=TIERS,
        static_blocks=demo_blocks(),
    )
    transport = httpx.ASGITransport(app=build_app(service.gateway))
    body = {"prompt": "Summarise the passage."}
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost", timeout=5) as http:
            assert (await http.post("/v1/complete", json=body)).status_code == 200

            assert (await _cli(monkeypatch, capsys, ENGAGE_DRILL))[0] == 0
            assert await _redis_flag(service_flag) == "engaged"
            refused = await http.post("/v1/complete", json=body)
            assert (refused.status_code, refused.json()) == (
                503,
                {"refused": True, "reason": "spend_cap_engaged"},
            )

            clear = ["clear", "--operator", "ops-oncall", "--reason", "drill over"]
            assert (await _cli(monkeypatch, capsys, clear, stdin=PHRASE + "\n"))[0] == 0
            assert await _redis_flag(service_flag) == "clear"
            served = await http.post("/v1/complete", json=body)
            assert served.status_code == 200
            assert served.json()["model"] == "model-large"
        assert await redis.get(default_key) == untouched, "the default namespace was not touched"
    finally:
        await service.aclose()


@pytest.mark.parametrize("scope", ["Global", "globl", "global\n", "a" * 33])
def test_a_scope_the_gateway_does_not_read_is_refused(scope: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.parse_args(["--scope", scope, "engage", "--reason", "drill", "--actor", "ops"])
    assert exit_.value.code == 2
    assert "scope" in capsys.readouterr().err
    assert cli.parse_args(["--scope", "desk-2", "--custom-scope", "status"]).scope == "desk-2"
