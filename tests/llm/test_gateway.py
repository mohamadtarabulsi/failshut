"""The whole pipeline: PII -> cache guard -> breaker -> ledger row -> daily cap -> spend flag -> provider."""

import asyncio
import contextvars
import json
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import anyio
import asyncpg
import pytest
import redis.asyncio as aioredis
from pydantic import ValidationError
from structlog.testing import capture_logs

from agentfuse.core.clock import ManualClock
from agentfuse.core.db import PoolSource, SingleConnectionSource, create_pool
from agentfuse.core.decimal_money import usd_to_micros
from agentfuse.llm import gateway as gateway_module
from agentfuse.llm.budgets import BudgetAlert
from agentfuse.llm.circuit_breaker import BreakerState
from agentfuse.llm.daily_cap import Reservation
from agentfuse.llm.errors import (
    CacheGuardError,
    DailyCapUnavailableError,
    DuplicateRequestError,
    GatewayRefusedError,
    LedgerUnavailableError,
    NoModelAvailableError,
    ProviderRefusalError,
    ProviderRejectedAfterStartError,
    ProviderUnavailableError,
    ProviderValidationError,
    SpendCapEngagedError,
    UnknownTierError,
)
from agentfuse.llm.ledger import CostLedger, LedgerHold
from agentfuse.llm.pii import ScrubReport, scrub_text
from agentfuse.llm.pricing import LongContextPrice, ModelPrice, cost_usd
from agentfuse.llm.providers.fake import (
    FakeFailure,
    FakeHang,
    FakeReply,
    estimate_tokens,
    request_input_tokens,
)
from agentfuse.llm.spend_cap import CLEAR, SpendCapGuard
from agentfuse.llm.types import LLMRequest, Message, ProviderRequest, ProviderResponse, Usage
from tests.llm.stack import PRICE, ask, build_stack

Fixtures = tuple[SingleConnectionSource, aioredis.Redis, str, ManualClock]


@pytest.fixture
def infra(db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock) -> Fixtures:
    return db, redis, key_prefix, clock


async def test_happy_path_prices_exactly_and_writes_one_ledger_row(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    response = await stack.gateway.complete(ask())
    assert response.model == "model-a"
    assert response.attempts == (("model-a", "ok"),)
    assert response.cost_usd == cost_usd(PRICE, response.usage)
    assert response.prefix_sha256 is not None
    sent = stack.primary.calls[0]
    assert sent.system[-1]["cache_control"] == {"type": "ephemeral"}
    row = await db_conn.fetchrow(
        "SELECT model, cost_usd FROM llm_cost_ledger WHERE request_id = $1", response.request_id
    )
    assert row is not None
    assert row["model"] == "model-a"
    assert row["cost_usd"] == response.cost_usd
    assert await stack.daily_cap.spent_usd("primary") == response.cost_usd


async def test_pii_is_scrubbed_before_the_provider_sees_it(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    response = await stack.gateway.complete(ask("Email jane@example.com from 192.0.2.7"))
    assert stack.primary.calls[0].messages[0].content == "Email [redacted:email] from [redacted:ipv4]"
    assert response.pii_redactions == 2


async def test_a_secret_in_a_prefixed_variable_never_reaches_the_provider(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    live_shaped = "sk_" + "live_" + "51Habcdef" + "GHIJKL0123"  # the shape of a key, not a key
    response = await stack.gateway.complete(ask(f"Fix my config:\nPAYMENTS_API_KEY={live_shaped}\n"))
    assert (
        stack.primary.calls[0].messages[0].content == "Fix my config:\nPAYMENTS_API_KEY=[redacted:api_key]\n"
    )
    assert response.pii_redactions == 1


async def test_listed_cards_and_camel_case_keys_never_reach_the_provider(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    card, other_card = "4111" + "1111" * 3, "55" + "0" * 13 + "4"  # Luhn-valid test numbers
    token = "abc123" + "def456ghi789"
    prompt = f'cards: {card} {other_card}\nJane 555-123-4567 {card} exp 12/28\n{{"accessToken": "{token}"}}'
    response = await stack.gateway.complete(ask(prompt))
    assert stack.primary.calls[0].messages[0].content == (
        "cards: [redacted:card] [redacted:card]\n"
        "Jane [redacted:phone] [redacted:card] exp 12/28\n"
        '{"accessToken": "[redacted:api_key]"}'
    )
    assert response.pii_redactions == 5


async def test_labels_glued_values_and_live_numbers_reach_the_provider_as_intended(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    aws_shaped = "AKIA" + "TESTONLY" + "ABCDEFGH"  # the shape of a key, not a key
    token = "abcd1234" + "efgh5678"
    prompt = (
        f"Rotate this. API Key: {token}\n**Password:** {token}\n"
        f"creds for the job\u200b{aws_shaped}\ncall me\u200b555-123-4567\n"
        '{"time": 1733832000, "pnl": "+152340.25"}'
    )
    response = await stack.gateway.complete(ask(prompt))
    assert stack.primary.calls[0].messages[0].content == (
        "Rotate this. API Key: [redacted:api_key]\n**Password:** [redacted:api_key]\n"
        "creds for the job\u200b[redacted:aws_key]\ncall me\u200b[redacted:phone]\n"
        '{"time": 1733832000, "pnl": "+152340.25"}'
    )
    assert response.pii_redactions == 4


async def test_a_long_message_of_authorization_keys_does_not_stall_the_gateway(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await stack.gateway.complete(ask(("authorization=" * 15_000)[:200_000]))
    assert loop.time() - started < 5.0


CALLER = contextvars.ContextVar[str]("caller", default="-")
LONG_TEXT = "Email jane@example.com. " + "Plain words, nothing to redact. " * 40


async def test_messages_are_scrubbed_off_the_event_loop(
    infra: Fixtures, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[tuple[int, str]] = []

    def recording_scrub(text: str) -> tuple[str, ScrubReport]:
        threads.append((threading.get_ident(), CALLER.get()))
        return scrub_text(text)

    monkeypatch.setattr(gateway_module, "scrub_text", recording_scrub)
    stack = build_stack(*infra)
    CALLER.set("request-0001")  # what structlog's bound context variables ride on
    response = await stack.gateway.complete(ask(LONG_TEXT))
    assert response.pii_redactions == 1
    assert threads
    assert all(ident != threading.get_ident() for ident, _ in threads)
    assert {caller for _, caller in threads} == {"request-0001"}, "the thread sees the caller's context"


async def test_long_scrubs_run_one_at_a_time_and_leave_short_calls_and_the_executor_free(
    infra: Fixtures, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Long scrubs must not fill the default executor; host lookups run there."""
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    lock = threading.Lock()
    running = [0, 0]  # now, most at once

    def slow_scrub(text: str) -> tuple[str, ScrubReport]:
        if len(text) > 1024:
            with lock:
                running[0] += 1
                running[1] = max(running)
            loop.call_soon_threadsafe(started.set)
            release.wait(10)
            with lock:
                running[0] -= 1
        return scrub_text(text)

    monkeypatch.setattr(gateway_module, "scrub_text", slow_scrub)
    stack = build_stack(*infra)
    checked, all_checked = [0], asyncio.Event()
    original_check = stack.spend_cap.check

    async def counted_check() -> None:
        await original_check()
        checked[0] += 1
        if checked[0] == 40:
            all_checked.set()

    monkeypatch.setattr(stack.spend_cap, "check", counted_check)
    burst = [asyncio.ensure_future(stack.gateway.complete(ask(LONG_TEXT))) for _ in range(40)]
    try:
        await asyncio.wait_for(asyncio.gather(all_checked.wait(), started.wait()), timeout=5)
        await asyncio.sleep(0.05)  # every call of the burst is at its scrub now
        await asyncio.wait_for(asyncio.to_thread(int), timeout=2)
        short = await asyncio.wait_for(stack.gateway.complete(ask("Email jane@example.com")), timeout=5)
        assert short.pii_redactions == 1
    finally:
        release.set()
    responses = await asyncio.gather(*burst)
    assert [r.pii_redactions for r in responses] == [1] * 40
    assert running[1] == 1, "one long scrub at a time"


async def test_a_long_request_the_cache_guard_refuses_raises_its_own_error(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    request = LLMRequest(
        tier="standard",
        static_blocks=("todays_prices",),
        messages=(Message(role="user", content=LONG_TEXT),),
        max_output_tokens=10,
    )
    with pytest.raises(CacheGuardError):
        await stack.gateway.complete(request)
    assert stack.primary.calls == []


async def test_a_message_at_the_size_bound_may_grow_when_scrubbed(infra: Fixtures) -> None:
    # The one IP grows from 8 chars to 15: the text ends 7 over the bound.
    text = ("client 10.0.0.1 connected\n" + "GET /api/orders 200 12ms\n" * 10_000)[:200_000]
    stack = build_stack(*infra)
    response = await stack.gateway.complete(ask(text))
    sent = stack.primary.calls[0].messages[0].content
    assert sent.startswith("client [redacted:ipv4] connected\n")
    assert len(sent) == 200_007
    assert response.pii_redactions == 1


async def test_secrets_inside_escaped_tool_output_never_reach_the_provider(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    secret = "Tr0ub4dor" + "Xk9pQ2mZ"  # the shape of a password, not a password
    body = "MIIEvQIBADANBgkqhkiG9w0B" + "AQEFAASCBKcwggSjAgEAAoIB"  # the shape of a key body
    dashes = "-" * 5
    key = f"{dashes}BEGIN PRIVATE KEY{dashes}\n{body}\n{body[::-1]}\n{dashes}END PRIVATE KEY{dashes}\n"
    tool_result = json.dumps(
        {"tool": "read_file", "content": json.dumps({"password": secret, "private_key": key})}
    )
    response = await stack.gateway.complete(ask(f"Here is the tool output:\n{tool_result}"))
    sent = stack.primary.calls[0].messages[0].content
    assert secret not in sent
    assert body not in sent
    assert body[::-1] not in sent
    assert response.pii_redactions == 2


# Made-up rates: every rate doubles above 2,000 prompt tokens.
LONG_PRICED = ModelPrice(
    input_per_mtok=Decimal("3"),
    output_per_mtok=Decimal("15"),
    cache_read_per_mtok=Decimal("0.3"),
    cache_write_per_mtok=Decimal("3.75"),
    long_context=LongContextPrice(
        above_input_tokens=2000,
        input_per_mtok=Decimal("6"),
        output_per_mtok=Decimal("30"),
        cache_read_per_mtok=Decimal("0.6"),
        cache_write_per_mtok=Decimal("7.5"),
    ),
)
LONG_PROMPT = "Summarise this passage. " + "x" * 12_000


async def test_a_long_prompt_is_ledgered_at_long_context_rates(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra, primary_price=LONG_PRICED)
    response = await stack.gateway.complete(ask(LONG_PROMPT))
    usage = response.usage
    assert usage.input_tokens > 2000
    assert response.cost_usd == (6 * usage.input_tokens + 30 * usage.output_tokens) / Decimal(1_000_000)
    ledgered = await db_conn.fetchval(
        "SELECT cost_usd FROM llm_cost_ledger WHERE request_id = $1", response.request_id
    )
    assert ledgered == response.cost_usd
    assert await stack.daily_cap.spent_usd("primary") == response.cost_usd


async def test_a_long_prompt_reserves_its_worst_case_at_long_context_rates(infra: Fixtures) -> None:
    # Worst case: ~$0.048 at base rates, ~$0.097 at long-context rates. Cap is $0.07.
    stack = build_stack(*infra, primary_price=LONG_PRICED, daily_caps={"primary": "0.07", "backup": "10"})
    response = await stack.gateway.complete(ask(LONG_PROMPT))
    assert response.attempts == (("model-a", "daily_cap_exceeded"), ("model-b", "ok"))
    assert stack.primary.calls == []


async def test_provider_outage_falls_back_and_the_breaker_stops_calling_it(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    stack.primary.set_outage("model-a", ProviderUnavailableError("503"))
    for _ in range(5):
        response = await stack.gateway.complete(ask())
        assert response.model == "model-b"
    assert len(stack.primary.calls_for("model-a")) == 3, (
        "after 3 failures the breaker refuses without calling"
    )
    assert stack.breakers.get("model-a").state is BreakerState.OPEN
    assert response.attempts == (("model-a", "breaker_open"), ("model-b", "ok"))
    assert await stack.daily_cap.spent_usd("primary") == Decimal(0), (
        "failed calls released their reservations"
    )


LEDGER_ROWS = "SELECT model, cost_usd, state FROM llm_cost_ledger WHERE request_id = $1 ORDER BY model"
MICRO = Decimal("0.000001")


async def test_timeout_falls_back_keeps_the_reservation_and_ledgers_the_worst_case(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    stack.primary.script("model-a", FakeHang())
    response = await stack.gateway.complete(ask())
    assert response.attempts == (("model-a", "ProviderTimeoutError"), ("model-b", "ok"))
    held = await stack.daily_cap.spent_usd("primary")
    assert held > 0, "a timed-out call may have billed"
    rows = await db_conn.fetch(LEDGER_ROWS, response.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "estimated"), ("model-b", "billed")]
    assert held - MICRO < rows[0]["cost_usd"] <= held, "the ledger holds the same worst case as the counter"
    assert rows[1]["cost_usd"] == response.cost_usd


async def test_a_timeout_alone_counts_toward_the_monthly_cap(infra: Fixtures) -> None:
    # Worst case is ~$0.0034 a call: one timeout leaves too little for another.
    stack = build_stack(*infra, monthly_cap="0.005")
    stack.primary.script("model-a", FakeHang())
    with pytest.raises(NoModelAvailableError):
        await stack.gateway.complete(ask(tier="solo"))
    with pytest.raises(SpendCapEngagedError, match="monthly cap reached"):
        await stack.gateway.complete(ask(tier="solo"))
    assert len(stack.primary.calls) == 1, "the unpriced timeout stopped further spend"


async def test_a_call_cancelled_in_flight_is_ledgered_at_its_worst_case(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra, provider_timeout_s=5)
    stack.primary.script("model-a", FakeHang())
    request = ask()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await stack.gateway.complete(request)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "estimated")]
    assert await stack.daily_cap.spent_usd("primary") >= rows[0]["cost_usd"] > 0


async def test_a_provider_that_breaks_its_contract_is_ledgered_at_its_worst_case(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    stack.primary.script("model-a", FakeFailure(RuntimeError("malformed body")))  # type: ignore[arg-type]
    request = ask()
    with pytest.raises(RuntimeError):
        await stack.gateway.complete(request)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "estimated")]


async def test_a_reply_that_is_not_a_provider_response_counts_as_a_broken_contract(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)

    async def returns_a_dict(request: object) -> object:
        return {"text": "hi", "usage": {"input_tokens": 1, "output_tokens": 1}}

    monkeypatch.setattr(stack.primary, "complete", returns_a_dict)
    request = ask()
    with pytest.raises(TypeError, match="returned dict, not a ProviderResponse"):
        await stack.gateway.complete(request)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "estimated")], "kept at the worst case"
    assert stack.breakers.get("model-a").failures_in_window == 1, "a broken reply is not a success"
    assert stack.backup.calls == []


async def test_a_failure_the_provider_did_not_bill_is_released_at_zero(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    stack.primary.script("model-a", FakeFailure(ProviderUnavailableError("503")))
    response = await stack.gateway.complete(ask())
    rows = await db_conn.fetch(LEDGER_ROWS, response.request_id)
    assert [(r["model"], r["state"], r["cost_usd"]) for r in rows] == [
        ("model-a", "released", Decimal(0)),
        ("model-b", "billed", response.cost_usd),
    ]


async def test_validation_error_is_not_retried_and_does_not_trip_the_breaker(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    for _ in range(5):
        stack.primary.script("model-a", FakeFailure(ProviderValidationError("bad request")))
        with pytest.raises(ProviderValidationError):
            await stack.gateway.complete(ask())
    assert stack.backup.calls == []
    assert stack.breakers.get("model-a").state is BreakerState.CLOSED
    assert await stack.daily_cap.spent_usd("primary") == Decimal(0)


async def test_daily_cap_exhaustion_falls_back_to_the_next_provider(infra: Fixtures) -> None:
    stack = build_stack(*infra, daily_caps={"primary": "0.0001", "backup": "10"})
    response = await stack.gateway.complete(ask())
    assert response.attempts == (("model-a", "daily_cap_exceeded"), ("model-b", "ok"))
    assert stack.primary.calls == []


async def test_every_model_unavailable_refuses_with_the_trail(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    stack.primary.set_outage("model-a", ProviderUnavailableError("503"))
    stack.backup.set_outage("model-b", ProviderUnavailableError("503"))
    with pytest.raises(NoModelAvailableError) as info:
        await stack.gateway.complete(ask())
    assert info.value.attempts == [
        ("model-a", "ProviderUnavailableError"),
        ("model-b", "ProviderUnavailableError"),
    ]


async def test_engaged_spend_flag_refuses_before_any_work(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    await stack.spend_cap.engage(reason="test", actor="tester")
    with pytest.raises(SpendCapEngagedError):
        await stack.gateway.complete(ask())
    assert stack.primary.calls == []
    assert stack.backup.calls == []


async def test_a_durable_engage_refuses_even_when_this_gateways_redis_key_reads_clear(
    infra: Fixtures, redis: aioredis.Redis, key_prefix: str, db_conn: asyncpg.Connection
) -> None:
    """Engaged under another key prefix: Postgres has it, our Redis key does not."""
    db, _, _, clock = infra
    stack = build_stack(*infra)
    other_prefix = SpendCapGuard(
        db,
        redis,
        CostLedger(db, timeout_s=5),
        monthly_cap_usd=Decimal(100),
        timeout_s=5,
        key_prefix=f"{key_prefix}:operator-shell",
        clock=clock,
    )
    assert await other_prefix.engage(reason="stop spend now", actor="ops@example.com") == ()
    await redis.set(f"{key_prefix}:spendcap:global", CLEAR)
    assert await stack.spend_cap.state() == CLEAR, "this gateway's own Redis key still reads clear"
    request = ask()
    with pytest.raises(SpendCapEngagedError, match="durable record"):
        await stack.gateway.complete(request)
    assert stack.primary.calls == []
    assert stack.backup.calls == []
    assert await db_conn.fetch(LEDGER_ROWS, request.request_id) == []
    assert await stack.daily_cap.spent_usd("primary") == Decimal(0)


async def test_flag_set_mid_pipeline_stops_the_call_and_releases_the_reservation(
    infra: Fixtures, monkeypatch: pytest.MonkeyPatch, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    original = stack.daily_cap.reserve

    async def reserve_then_another_worker_engages(provider: str, worst: Decimal, **kwargs: str | None):  # type: ignore[no-untyped-def]
        held = await original(provider, worst, **kwargs)
        await stack.spend_cap.engage(reason="another worker tripped the cap", actor="worker-2")
        return held

    monkeypatch.setattr(stack.daily_cap, "reserve", reserve_then_another_worker_engages)
    request = ask()
    with pytest.raises(SpendCapEngagedError):
        await stack.gateway.complete(request)
    assert stack.primary.calls == []
    assert await stack.daily_cap.spent_usd("primary") == Decimal(0)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "released")]


class BrokenSource:
    def __init__(self, error: Exception | None = None) -> None:
        self._error = error or OSError("ledger database unreachable")

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        raise self._error
        yield  # pragma: no cover


async def test_an_unwritable_ledger_refuses_before_any_provider_is_called(infra: Fixtures) -> None:
    stack = build_stack(*infra, ledger_db=BrokenSource())  # type: ignore[arg-type]
    with pytest.raises(LedgerUnavailableError):
        await stack.gateway.complete(ask())
    assert stack.primary.calls == []
    assert stack.backup.calls == []
    assert await stack.daily_cap.spent_usd("primary") == Decimal(0)


async def test_the_monthly_cap_is_never_passed_and_then_every_client_refuses(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    client_a = build_stack(*infra, monthly_cap="0.01")
    client_b = build_stack(*infra, monthly_cap="0.01")
    client_a.primary.script("model-a", *[FakeReply(output_tokens=200)] * 20)
    client_a.backup.script("model-b", *[FakeReply(output_tokens=200)] * 100)
    served: list[str] = []
    refusal: SpendCapEngagedError | None = None
    for _ in range(100):
        try:
            served.append((await client_a.gateway.complete(ask())).model)
        except SpendCapEngagedError as exc:
            refusal = exc
            break
    assert refusal is not None
    assert "monthly cap reached" in str(refusal)
    assert served[:2] == ["model-a", "model-a"]
    assert "model-b" in served, "once the dear model no longer fits, the cheap one still does"
    spent = await db_conn.fetchval("SELECT sum(cost_usd) FROM llm_cost_ledger")
    assert spent <= Decimal("0.01"), "reservations never let spend pass the cap"
    with pytest.raises(SpendCapEngagedError):
        await client_b.gateway.complete(ask())
    assert client_b.primary.calls == []


async def test_a_concurrent_burst_cannot_pass_the_monthly_cap(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra, monthly_cap="0.01")
    stack.primary.script("model-a", *[FakeReply(output_tokens=200, latency_s=0.05)] * 50)
    outcomes = await asyncio.gather(
        *(stack.gateway.complete(ask(tier="solo")) for _ in range(50)), return_exceptions=True
    )
    served = [o for o in outcomes if not isinstance(o, BaseException)]
    refused = [o for o in outcomes if isinstance(o, BaseException)]
    assert 0 < len(served) < 50
    assert all(isinstance(o, NoModelAvailableError) for o in refused), "crowded out, not stopped"
    assert not await stack.spend_cap.is_engaged(), "calls in flight do not trip the operator's flag"
    spent = await db_conn.fetchval("SELECT sum(cost_usd) FROM llm_cost_ledger")
    assert spent <= Decimal("0.01"), f"50 concurrent calls spent ${spent} against a $0.01 cap"
    assert len(stack.primary.calls) == len(served), "no refused call reached the provider"


async def test_a_reused_request_id_is_refused_before_it_can_bill_twice(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    first = ask()
    await stack.gateway.complete(first)
    replay = first.model_copy()
    with pytest.raises(DuplicateRequestError):
        await stack.gateway.complete(replay)
    stack.primary.set_outage("model-a", ProviderUnavailableError("503"))
    with pytest.raises(DuplicateRequestError):
        await stack.gateway.complete(replay)  # nor through another model
    assert len(stack.primary.calls) == 1
    assert stack.backup.calls == []
    assert await db_conn.fetchval("SELECT count(*) FROM llm_cost_ledger") == 1


async def test_a_request_id_can_be_retried_after_failures_that_certainly_did_not_bill(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    request = ask()
    stack.primary.script("model-a", FakeFailure(ProviderUnavailableError("503")))
    stack.backup.script("model-b", FakeFailure(ProviderUnavailableError("503")))
    with pytest.raises(NoModelAvailableError):
        await stack.gateway.complete(request)
    response = await stack.gateway.complete(request)
    assert response.model == "model-a"
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "billed"), ("model-b", "released")]


async def test_a_billed_refusal_is_recorded_at_its_exact_cost(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    usage = Usage(input_tokens=5_000, output_tokens=800)
    stack.primary.script("model-a", FakeFailure(ProviderRefusalError("declined", usage=usage)))
    request = ask()
    with pytest.raises(ProviderRefusalError):
        await stack.gateway.complete(request)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"], r["cost_usd"]) for r in rows] == [
        ("model-a", "billed", cost_usd(PRICE, usage))
    ]
    assert await stack.daily_cap.spent_usd("primary") == cost_usd(PRICE, usage)
    assert stack.backup.calls == [], "a refusal is not retried on another model"


async def test_a_refusal_without_usage_is_kept_at_its_worst_case(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    stack.primary.script("model-a", FakeFailure(ProviderRefusalError("declined")))
    request = ask()
    with pytest.raises(ProviderRefusalError):
        await stack.gateway.complete(request)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "estimated")]
    assert rows[0]["cost_usd"] > 0


async def test_a_charge_above_the_prices_is_what_the_ledger_and_the_caps_record(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)
    usage = Usage(input_tokens=1_000, output_tokens=100)
    charged = cost_usd(PRICE, usage) + Decimal("0.005")  # a fee the token prices leave out

    async def charges_more(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(text="hi", usage=usage, model=request.model, billed_usd=charged)

    monkeypatch.setattr(stack.primary, "complete", charges_more)
    with capture_logs() as logs:
        response = await stack.gateway.complete(ask())
    assert response.cost_usd == charged
    rows = await db_conn.fetch(LEDGER_ROWS, response.request_id)
    assert [(r["model"], r["state"], r["cost_usd"]) for r in rows] == [("model-a", "billed", charged)]
    assert await stack.daily_cap.spent_usd("primary") == charged
    [warning] = [entry for entry in logs if entry["event"] == "gateway.charge_above_prices"]
    assert warning["reported_usd"] == str(charged)
    assert warning["priced_usd"] == str(cost_usd(PRICE, usage))
    assert warning["model"] == "model-a"
    assert warning["request_id"] == response.request_id


@pytest.mark.parametrize("below", [Decimal(0), Decimal("0.000001")])
async def test_a_charge_at_or_below_the_prices_leaves_the_price(
    infra: Fixtures, monkeypatch: pytest.MonkeyPatch, below: Decimal
) -> None:
    stack = build_stack(*infra)
    usage = Usage(input_tokens=1_000, output_tokens=100)

    async def charges_less(request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            text="hi", usage=usage, model=request.model, billed_usd=cost_usd(PRICE, usage) - below
        )

    monkeypatch.setattr(stack.primary, "complete", charges_less)
    with capture_logs() as logs:
        response = await stack.gateway.complete(ask())
    assert response.cost_usd == cost_usd(PRICE, usage), "the ledger never records less than the prices"
    assert not [entry for entry in logs if entry["event"] == "gateway.charge_above_prices"]


async def test_a_billed_refusal_reporting_a_higher_charge_is_recorded_at_that_charge(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    usage = Usage(input_tokens=5_000, output_tokens=800)
    charged = cost_usd(PRICE, usage) * 2
    stack.primary.script(
        "model-a", FakeFailure(ProviderRefusalError("declined", usage=usage, billed_usd=charged))
    )
    request = ask()
    with pytest.raises(ProviderRefusalError):
        await stack.gateway.complete(request)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"], r["cost_usd"]) for r in rows] == [("model-a", "billed", charged)]
    assert await stack.daily_cap.spent_usd("primary") == charged


@pytest.mark.parametrize("odd", [Decimal("NaN"), Decimal("Infinity"), None])
async def test_a_charge_that_is_not_a_finite_number_is_ignored(
    infra: Fixtures, db_conn: asyncpg.Connection, odd: Decimal | None
) -> None:
    stack = build_stack(*infra)
    usage = Usage(input_tokens=5_000, output_tokens=800)
    stack.primary.script(
        "model-a", FakeFailure(ProviderRefusalError("declined", usage=usage, billed_usd=odd))
    )
    request = ask()
    with pytest.raises(ProviderRefusalError):
        await stack.gateway.complete(request)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["state"], r["cost_usd"]) for r in rows] == [("billed", cost_usd(PRICE, usage))]


async def test_a_rejection_after_the_provider_started_keeps_the_worst_case_and_is_not_retried(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    for _ in range(5):
        stack.primary.script("model-a", FakeFailure(ProviderRejectedAfterStartError("prompt too long")))
        request = ask()
        with pytest.raises(ProviderRejectedAfterStartError):
            await stack.gateway.complete(request)
        rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
        assert [(r["model"], r["state"]) for r in rows] == [("model-a", "estimated")]
        assert rows[0]["cost_usd"] > 0, "the provider may have billed the work it did"
    assert stack.backup.calls == [], "the request itself was wrong: no other model is tried"
    assert stack.breakers.get("model-a").state is BreakerState.CLOSED, "it says nothing about health"


async def test_a_daily_counter_lost_mid_day_is_rebuilt_from_the_ledger(
    infra: Fixtures, redis: aioredis.Redis, key_prefix: str
) -> None:
    stack = build_stack(*infra, daily_caps={"primary": "0.01", "backup": "10"})
    stack.primary.script("model-a", *[FakeReply(output_tokens=200)] * 20)
    served_by_a = 0
    with capture_logs() as first_day:
        while (await stack.gateway.complete(ask())).model == "model-a":
            served_by_a += 1
    started = [(e["event"], e["log_level"]) for e in first_day if e["event"].startswith("daily_cap.")]
    assert started == [("daily_cap.counter_started", "info")] * 2, "a new day's counter is routine"
    spent = await stack.daily_cap.spent_usd("primary")
    await redis.delete(*[key async for key in redis.scan_iter(match=f"{key_prefix}:dailycap:primary:*")])
    with capture_logs() as lost:
        response = await stack.gateway.complete(ask())
    assert [(e["event"], e["log_level"]) for e in lost if e["event"].startswith("daily_cap.")] == [
        ("daily_cap.rebuilt_from_ledger", "warning")
    ]
    assert response.attempts[0] == ("model-a", "daily_cap_exceeded"), "losing Redis did not re-arm the cap"
    assert len(stack.primary.calls) == served_by_a
    assert await stack.daily_cap.spent_usd("primary") == spent


DAY_MICROS = (
    "SELECT COALESCE(SUM(CEIL(cost_usd * 1000000)), 0)::bigint FROM llm_cost_ledger WHERE provider = $1"
)


async def test_a_burst_at_the_start_of_a_day_counts_each_attempt_once(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All rows are written before any reservation; the counter starts from them."""
    stack = build_stack(*infra)
    burst = 40
    every_row_written = asyncio.Barrier(burst)
    original = stack.daily_cap.reserve

    async def once_every_row_is_written(provider: str, worst: Decimal, **kwargs: str | None) -> Reservation:
        await every_row_written.wait()
        return await original(provider, worst, **kwargs)

    monkeypatch.setattr(stack.daily_cap, "reserve", once_every_row_is_written)
    with capture_logs() as logs:
        responses = await asyncio.gather(*(stack.gateway.complete(ask(tier="solo")) for _ in range(burst)))
    assert [r.model for r in responses] == ["model-a"] * burst
    counted = usd_to_micros(await stack.daily_cap.spent_usd("primary"))
    assert counted == await db_conn.fetchval(DAY_MICROS, "primary"), "each attempt is counted once"
    events = [(e["event"], e["log_level"]) for e in logs if e["event"].startswith("daily_cap.")]
    assert events == [("daily_cap.counter_started", "info")], (
        "a new day's counter is routine, even in a burst"
    )


async def test_an_attempt_a_rebuilt_counter_counted_is_taken_out_when_its_reservation_fails(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)
    other_call = Decimal("0.001")

    async def rebuilt_by_another_call_then_unreachable(provider: str, worst: Decimal, **_: object) -> None:
        # Another call rebuilds the counter, then Redis fails for this one.
        await original(provider, other_call)
        raise DailyCapUnavailableError("daily cap counter unreadable")

    original = stack.daily_cap.reserve
    monkeypatch.setattr(stack.daily_cap, "reserve", rebuilt_by_another_call_then_unreachable)
    request = ask(tier="solo")
    with pytest.raises(DailyCapUnavailableError):
        await stack.gateway.complete(request)
    assert await stack.gateway.drain()
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "released")]
    assert await stack.daily_cap.spent_usd("primary") == other_call, "only the other call is counted"
    assert stack.primary.calls == []


async def test_a_cancel_just_after_the_ledger_row_commits_still_releases_it(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled while the committed row's connection goes back to the pool."""
    stack = build_stack(*infra)
    returning_the_connection = asyncio.Event()
    original = stack.ledger.reserve

    async def committed_then_slow_to_return(**kwargs: Any) -> LedgerHold:
        hold = await original(**kwargs)
        returning_the_connection.set()
        await asyncio.sleep(0.05)
        return hold

    monkeypatch.setattr(stack.ledger, "reserve", committed_then_slow_to_return)
    request = ask(tier="solo")
    call = asyncio.ensure_future(stack.gateway.complete(request))
    await returning_the_connection.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert await stack.gateway.drain()
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"], r["cost_usd"]) for r in rows] == [("model-a", "released", Decimal(0))]
    assert await stack.daily_cap.spent_usd("primary") == Decimal(0)
    assert stack.primary.calls == []
    assert stack.breakers.get("model-a").state is BreakerState.CLOSED


async def test_a_cancel_scope_that_cancels_at_every_await_leaves_no_row_reserved(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """anyio redelivers a cancellation at every await, so clean-up awaited by the caller is cut short."""
    stack = build_stack(*infra)
    original = stack.daily_cap.reserve

    async def slow_redis(provider: str, worst: Decimal, **kwargs: str | None) -> Reservation:
        await asyncio.sleep(0.2)
        return await original(provider, worst, **kwargs)

    monkeypatch.setattr(stack.daily_cap, "reserve", slow_redis)
    request = ask(tier="solo")
    with anyio.move_on_after(0.05) as scope:
        await stack.gateway.complete(request)
    assert scope.cancelled_caught
    assert await stack.gateway.drain()
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"], r["cost_usd"]) for r in rows] == [("model-a", "released", Decimal(0))]
    assert await stack.daily_cap.spent_usd("primary") == Decimal(0)
    assert stack.primary.calls == []


async def test_a_call_cancelled_while_it_settles_still_records_the_exact_cost(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)
    settling = asyncio.Event()
    original = stack.daily_cap.settle

    async def slow_settle(reservation: Reservation, actual: Decimal) -> None:
        settling.set()
        await asyncio.sleep(0.05)
        await original(reservation, actual)

    monkeypatch.setattr(stack.daily_cap, "settle", slow_settle)
    request = ask(tier="solo")
    call = asyncio.ensure_future(stack.gateway.complete(request))
    await settling.wait()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert await stack.gateway.drain()
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "billed")], "the provider replied"
    usage = Usage(
        input_tokens=request_input_tokens(stack.primary.calls[0]), output_tokens=estimate_tokens("ok")
    )
    assert rows[0]["cost_usd"] == cost_usd(PRICE, usage), "settled to the exact cost, not the worst case"
    assert usd_to_micros(await stack.daily_cap.spent_usd("primary")) == await db_conn.fetchval(
        DAY_MICROS, "primary"
    )


async def test_drain_waits_for_a_caller_cancelled_while_the_provider_cleans_up(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server shutting down cancels its requests and drains in the same tick."""
    stack = build_stack(*infra, provider_timeout_s=5)
    at_provider = asyncio.Event()

    async def closes_its_stream_when_cancelled(request: ProviderRequest) -> ProviderResponse:
        at_provider.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # as an HTTP client does when it closes its stream
            raise
        raise AssertionError("cancelled before this")

    monkeypatch.setattr(stack.primary, "complete", closes_its_stream_when_cancelled)
    request = ask(tier="solo")
    call = asyncio.ensure_future(stack.gateway.complete(request))
    await at_provider.wait()
    call.cancel()
    assert await stack.gateway.drain()
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "estimated")], "kept at the worst case"
    with pytest.raises(asyncio.CancelledError):
        await call


async def test_drain_waits_for_bookkeeping_started_while_it_waits(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)
    reserving = asyncio.Event()
    withdrawn: list[str] = []
    original_withdraw = stack.daily_cap.withdraw

    async def slow_then_unreachable(provider: str, worst: Decimal, **_: object) -> Reservation:
        reserving.set()
        await asyncio.sleep(0.05)
        raise DailyCapUnavailableError("daily cap counter unreadable")

    async def slow_withdraw(provider: str, worst: Decimal, **kwargs: Any) -> None:
        await asyncio.sleep(0.05)
        await original_withdraw(provider, worst, **kwargs)
        withdrawn.append(provider)

    monkeypatch.setattr(stack.daily_cap, "reserve", slow_then_unreachable)
    monkeypatch.setattr(stack.daily_cap, "withdraw", slow_withdraw)
    request = ask(tier="solo")
    call = asyncio.ensure_future(stack.gateway.complete(request))
    await reserving.wait()
    assert await stack.gateway.drain()
    assert withdrawn == ["primary"], "the withdraw the admission started is waited for too"
    with pytest.raises(DailyCapUnavailableError):
        await call
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "released")]


async def test_a_drained_gateway_refuses_new_calls_before_any_work(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    await stack.gateway.complete(ask())
    assert await stack.gateway.drain()
    with pytest.raises(GatewayRefusedError, match="shutting down") as refused:
        await stack.gateway.complete(ask())
    assert refused.value.reason == "gateway_closed"
    assert len(stack.primary.calls) == 1


async def test_a_spend_evaluation_cut_off_by_shutdown_does_not_engage_the_flag(
    infra: Fixtures, monkeypatch: pytest.MonkeyPatch
) -> None:
    """drain() gave up and the pool closed mid-settle: one worker stops, not all."""
    stack = build_stack(*infra)
    settling = asyncio.Event()
    original_settle = stack.daily_cap.settle

    async def slow_settle(reservation: Reservation, actual: Decimal) -> None:
        settling.set()
        await asyncio.sleep(0.2)
        await original_settle(reservation, actual)

    async def pool_closing() -> Decimal:
        raise asyncpg.InterfaceError("pool is closing")

    monkeypatch.setattr(stack.daily_cap, "settle", slow_settle)
    monkeypatch.setattr(stack.spend_cap, "evaluate", pool_closing)
    call = asyncio.ensure_future(stack.gateway.complete(ask(tier="solo")))
    await settling.wait()
    with capture_logs() as logs:
        assert not await stack.gateway.drain(timeout_s=0.05)
        await call
    assert await stack.spend_cap.state() == CLEAR
    events = [(e["event"], e["log_level"]) for e in logs if e["event"].startswith(("gateway.", "spend_cap."))]
    assert ("gateway.spend_evaluation_skipped_closing", "critical") in events
    assert not [event for event, _ in events if event.startswith("spend_cap.")]


async def test_a_settle_held_up_past_the_statement_timeout_lands_once_the_database_frees(
    scratch_database: str,
    redis: aioredis.Redis,
    key_prefix: str,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = await create_pool(scratch_database, connect_timeout_s=5, statement_timeout_s=5)
    locker = await asyncpg.connect(scratch_database)
    try:
        stack = build_stack(
            PoolSource(pool, acquire_timeout_s=5), redis, key_prefix, clock, statement_timeout_s=0.2
        )
        at_provider, stalled = asyncio.Event(), asyncio.Event()
        original = stack.primary.complete

        async def replies_once_the_database_stalls(request: ProviderRequest) -> ProviderResponse:
            at_provider.set()
            await stalled.wait()
            return await original(request)

        monkeypatch.setattr(stack.primary, "complete", replies_once_the_database_stalls)
        request = ask(tier="solo")
        call = asyncio.ensure_future(stack.gateway.complete(request))
        await at_provider.wait()
        stall = locker.transaction()
        await stall.start()
        # Lock the month's totals row that every ledger update touches.
        await locker.execute("SELECT 1 FROM llm_spend_months FOR UPDATE")
        with capture_logs() as logs:
            stalled.set()
            response = await call
            await asyncio.sleep(0.6)  # several tries, each cut off by the statement timeout
            await stall.rollback()
            assert await stack.gateway.drain()
        row = await pool.fetchrow(LEDGER_ROWS, request.request_id)
        assert (row["state"], row["cost_usd"]) == ("billed", response.cost_usd), (
            "the exact cost, not the hold"
        )
        month = await pool.fetchrow("SELECT spent_usd, reserved_usd FROM llm_spend_months")
        assert (month["spent_usd"], month["reserved_usd"]) == (response.cost_usd, 0)
        events = [e["event"] for e in logs if e["event"].startswith("gateway.ledger_update")]
        assert events[0] == "gateway.ledger_update_retrying"
        assert events[-1] == "gateway.ledger_update_recovered"
        assert "gateway.ledger_update_failed" not in events
    finally:
        await locker.close()
        await pool.close()


async def test_a_ledger_update_drain_gives_up_on_logs_what_the_row_should_hold(
    infra: Fixtures, db_conn: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)

    async def never_lands(*_: object) -> None:
        raise TimeoutError

    monkeypatch.setattr(stack.ledger, "settle", never_lands)
    request = ask(tier="solo")
    with capture_logs() as logs:
        response = await stack.gateway.complete(request)
        assert not await stack.gateway.drain(timeout_s=0.3)
    rows = await db_conn.fetch(LEDGER_ROWS, request.request_id)
    assert [(r["model"], r["state"]) for r in rows] == [("model-a", "reserved")], "still counted"
    failed = [e for e in logs if e["event"] == "gateway.ledger_update_failed"]
    assert [(e["log_level"], e["state"], e["cost_usd"], e["model"]) for e in failed] == [
        ("critical", "billed", str(response.cost_usd), "model-a")
    ], "enough for an operator to settle the row exactly"
    assert failed[0]["usage"] == response.usage.model_dump()


async def test_a_ledger_update_that_breaks_is_logged_with_what_the_row_should_hold(
    infra: Fixtures, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)

    async def broken(*_: object) -> None:
        raise RuntimeError("a bug, not a database error")

    monkeypatch.setattr(stack.ledger, "settle", broken)
    with capture_logs() as logs, pytest.raises(RuntimeError):
        await stack.gateway.complete(ask(tier="solo"))
    assert await stack.gateway.drain(timeout_s=1)
    failed = [
        (e["state"], e["model"], e["error"]) for e in logs if e["event"] == "gateway.ledger_update_failed"
    ]
    assert failed == [("billed", "model-a", repr(RuntimeError("a bug, not a database error")))]


async def test_an_attempt_written_before_midnight_is_counted_on_that_day(
    infra: Fixtures, redis: aioredis.Redis, key_prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)
    stack.clock.set_wall(datetime(2026, 1, 15, 23, 59, 59, 990_000, tzinfo=UTC))
    original = stack.ledger.reserve

    async def midnight_passes_as_it_commits(**kwargs: Any) -> LedgerHold:
        hold = await original(**kwargs)
        stack.clock.advance(0.02)  # it waited on the month's row while the day turned
        return hold

    monkeypatch.setattr(stack.ledger, "reserve", midnight_passes_as_it_commits)
    response = await stack.gateway.complete(ask(tier="solo"))
    counters = [await redis.get(f"{key_prefix}:dailycap:primary:2026-01-{day}") for day in (15, 16)]
    assert counters == [str(usd_to_micros(response.cost_usd)), None], "on the day of its ledger row"


async def test_a_ledger_timeout_is_logged_by_name(infra: Fixtures) -> None:
    stack = build_stack(*infra, ledger_db=BrokenSource(TimeoutError()))  # type: ignore[arg-type]
    with capture_logs() as logs, pytest.raises(LedgerUnavailableError):
        await stack.gateway.complete(ask())
    errors = [e["error"] for e in logs if e["event"] == "gateway.ledger_unavailable_refusing"]
    assert errors == ["TimeoutError()"], "an exception with no message is still named"


async def test_a_raising_alert_sink_never_skips_the_spend_evaluation(
    infra: Fixtures, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)
    evaluated: list[bool] = []
    original = stack.spend_cap.evaluate

    async def spy() -> Decimal:
        evaluated.append(True)
        return await original()

    def failing_sink(alert: BudgetAlert) -> None:
        raise RuntimeError("alert webhook returned 500")

    monkeypatch.setattr(stack.spend_cap, "evaluate", spy)
    monkeypatch.setattr(stack.gateway._budgets, "_sink", failing_sink)
    response = await stack.gateway.complete(ask(max_output_tokens=60_000, text="x" * 150_000))
    assert response.model == "model-a", "a broken alert does not fail a billed call"
    assert evaluated == [True]


def test_a_request_id_is_a_plain_token() -> None:
    with pytest.raises(ValidationError):
        LLMRequest(
            request_id="req-\x00-00000001", tier="standard", messages=ask().messages, max_output_tokens=10
        )
    assert LLMRequest(
        request_id="agent-step:0001.retry_2", tier="t", messages=ask().messages, max_output_tokens=1
    )


async def test_bad_tier_or_undeclared_block_refuses_before_any_provider_call(infra: Fixtures) -> None:
    stack = build_stack(*infra)
    with pytest.raises(UnknownTierError):
        await stack.gateway.complete(ask(tier="nonexistent"))
    request = LLMRequest(
        tier="standard", static_blocks=("todays_prices",), messages=ask().messages, max_output_tokens=10
    )
    with pytest.raises(CacheGuardError):
        await stack.gateway.complete(request)
    assert stack.primary.calls == []
