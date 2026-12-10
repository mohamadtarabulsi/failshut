"""The whole pipeline: PII -> cache guard -> breaker -> daily cap -> spend flag -> provider -> ledger."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal

import asyncpg
import pytest
import redis.asyncio as aioredis

from failclosed.core.clock import ManualClock
from failclosed.core.db import SingleConnectionSource
from failclosed.llm.circuit_breaker import BreakerState
from failclosed.llm.errors import (
    CacheGuardError,
    NoModelAvailableError,
    ProviderUnavailableError,
    ProviderValidationError,
    SpendCapEngagedError,
    UnknownTierError,
)
from failclosed.llm.pricing import cost_usd
from failclosed.llm.providers.fake import FakeFailure, FakeHang, FakeReply
from failclosed.llm.types import LLMRequest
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


LEDGER_ROWS = "SELECT model, cost_usd, estimated FROM llm_cost_ledger WHERE request_id = $1 ORDER BY model"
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
    assert [(r["model"], r["estimated"]) for r in rows] == [("model-a", True), ("model-b", False)]
    assert held - MICRO < rows[0]["cost_usd"] <= held, "the ledger holds the same worst case as the counter"
    assert rows[1]["cost_usd"] == response.cost_usd


async def test_a_timeout_alone_counts_toward_the_monthly_cap(infra: Fixtures) -> None:
    stack = build_stack(*infra, monthly_cap="0.001")
    stack.primary.script("model-a", FakeHang())
    with pytest.raises(NoModelAvailableError):
        await stack.gateway.complete(ask(tier="solo"))
    with pytest.raises(SpendCapEngagedError):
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
    assert [(r["model"], r["estimated"]) for r in rows] == [("model-a", True)]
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
    assert [(r["model"], r["estimated"]) for r in rows] == [("model-a", True)]


async def test_a_failure_the_provider_did_not_bill_writes_no_ledger_row(
    infra: Fixtures, db_conn: asyncpg.Connection
) -> None:
    stack = build_stack(*infra)
    stack.primary.script("model-a", FakeFailure(ProviderUnavailableError("503")))
    response = await stack.gateway.complete(ask())
    rows = await db_conn.fetch(LEDGER_ROWS, response.request_id)
    assert [(r["model"], r["estimated"]) for r in rows] == [("model-b", False)]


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


async def test_flag_set_mid_pipeline_stops_the_call_and_releases_the_reservation(
    infra: Fixtures, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = build_stack(*infra)
    original = stack.daily_cap.reserve

    async def reserve_then_another_worker_engages(provider: str, worst: Decimal):  # type: ignore[no-untyped-def]
        held = await original(provider, worst)
        await stack.spend_cap.engage(reason="another worker tripped the cap", actor="worker-2")
        return held

    monkeypatch.setattr(stack.daily_cap, "reserve", reserve_then_another_worker_engages)
    with pytest.raises(SpendCapEngagedError):
        await stack.gateway.complete(ask())
    assert stack.primary.calls == []
    assert await stack.daily_cap.spent_usd("primary") == Decimal(0)


class BrokenSource:
    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        raise OSError("ledger database unreachable")
        yield  # pragma: no cover


async def test_ledger_write_failure_engages_the_spend_flag(infra: Fixtures) -> None:
    stack = build_stack(*infra, ledger_db=BrokenSource())  # type: ignore[arg-type]
    await stack.gateway.complete(ask())
    with pytest.raises(SpendCapEngagedError):
        await stack.gateway.complete(ask())


async def test_burst_trips_the_spend_cap_and_every_client_refuses(infra: Fixtures) -> None:
    client_a = build_stack(*infra, monthly_cap="0.01")
    client_b = build_stack(*infra, monthly_cap="0.01")
    client_a.primary.script("model-a", *[FakeReply(output_tokens=200)] * 20)
    served = 0
    refused = False
    for _ in range(20):
        try:
            await client_a.gateway.complete(ask())
        except SpendCapEngagedError:
            refused = True
            break
        served += 1
    assert refused
    assert served == 4  # 4 x $0.003069 crosses $0.01; the 5th is refused
    with pytest.raises(SpendCapEngagedError):
        await client_b.gateway.complete(ask())
    assert client_b.primary.calls == []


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
