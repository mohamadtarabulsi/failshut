"""The OpenRouter adapter and its price loader, driven through a mock HTTP transport (no network, no key)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

import asyncpg
import httpx2
import pytest
import redis.asyncio as aioredis
from structlog.testing import capture_logs

from agentfuse.core.db import SingleConnectionSource
from agentfuse.llm.errors import (
    ProviderConnectionLostError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRefusalError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderValidationError,
)
from agentfuse.llm.pricing import LongContextPrice, ModelPrice
from agentfuse.llm.providers.openrouter import (
    API_KEY_ENV,
    ModelListUnavailableError,
    OpenRouterProvider,
    UnpricedModelError,
    openrouter_models,
    price_from_listing,
)
from agentfuse.llm.router import ModelSpec
from agentfuse.llm.stack import build_gateway
from agentfuse.llm.types import LLMRequest, Message, ProviderRequest, Usage

KEY = "or-test-key-0000"
PRICE = ModelPrice(
    input_per_mtok=Decimal("3"),
    output_per_mtok=Decimal("15"),
    cache_read_per_mtok=Decimal("0.3"),
    cache_write_per_mtok=Decimal("3.75"),
)
MODELS = [
    ModelSpec(name="acme/chat-large", provider="openrouter", price=PRICE),
    ModelSpec(name="acme/chat-small", provider="openrouter", price=PRICE),
]
REQUEST = ProviderRequest(
    request_id="req-00000001",
    model="acme/chat-large",
    system=({"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}},),
    messages=(Message(role="user", content="Hello"),),
    max_output_tokens=64,
    timeout_s=5.0,
)

Handler = Callable[[httpx2.Request], httpx2.Response]


def completion(
    text: object = "Hi.", *, finish: str = "stop", usage: object = None, **extra: Any
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "gen-1",
        "object": "chat.completion",
        "model": "acme/chat-large",
        "choices": [{"index": 0, "finish_reason": finish, "message": {"role": "assistant", "content": text}}],
        "usage": usage if usage is not None else {"prompt_tokens": 12, "completion_tokens": 3, "cost": 0.0},
    }
    body.update(extra)
    return body


def provider(handler: Handler, **kwargs: Any) -> tuple[OpenRouterProvider, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def record(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return handler(request)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(record))
    return OpenRouterProvider(MODELS, api_key=KEY, client=client, **kwargs), seen


def answer(status: int, body: object) -> Handler:
    def handle(_: httpx2.Request) -> httpx2.Response:
        if isinstance(body, bytes):
            return httpx2.Response(status, content=body)
        return httpx2.Response(status, json=body)

    return handle


async def call(handler: Handler, request: ProviderRequest = REQUEST) -> Any:
    adapter, _ = provider(handler)
    try:
        return await adapter.complete(request)
    finally:
        await adapter._client.aclose()


# --------------------------------------------------------------------------- the request


async def test_the_request_carries_the_model_messages_ceiling_and_a_price_cap() -> None:
    adapter, seen = provider(
        answer(200, completion()), app_url="https://app.example.com", app_title="Example"
    )
    try:
        response = await adapter.complete(REQUEST)
    finally:
        await adapter._client.aclose()
    assert response.text == "Hi."
    assert response.model == "acme/chat-large"
    [sent] = seen
    assert str(sent.url) == "https://openrouter.ai/api/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {KEY}"
    assert sent.headers["http-referer"] == "https://app.example.com"
    assert sent.headers["x-openrouter-title"] == "Example"
    body = json.loads(sent.content)
    assert body == {
        "model": "acme/chat-large",
        "messages": [
            {
                "role": "system",
                "content": [{"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}}],
            },
            {"role": "user", "content": "Hello"},
        ],
        "max_tokens": 64,
        "stream": False,
        "provider": {"max_price": {"prompt": 3.0, "completion": 15.0}},
    }, "one model, no retries, and OpenRouter may not route above the model's prices"


async def test_a_request_without_system_blocks_sends_no_system_message() -> None:
    adapter, seen = provider(answer(200, completion()))
    try:
        await adapter.complete(REQUEST.model_copy(update={"system": ()}))
    finally:
        await adapter._client.aclose()
    assert json.loads(seen[0].content)["messages"] == [{"role": "user", "content": "Hello"}]


async def test_a_model_without_a_price_is_refused_before_any_request() -> None:
    adapter, seen = provider(answer(200, completion()))
    try:
        with pytest.raises(ProviderValidationError, match="has no price"):
            await adapter.complete(REQUEST.model_copy(update={"model": "acme/unpriced"}))
    finally:
        await adapter._client.aclose()
    assert seen == []


async def test_the_key_comes_from_the_environment_and_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    with pytest.raises(RuntimeError, match=API_KEY_ENV):
        OpenRouterProvider(MODELS)
    with pytest.raises(RuntimeError, match=API_KEY_ENV):
        OpenRouterProvider(MODELS, api_key="  ")
    monkeypatch.setenv(API_KEY_ENV, "or-from-env")
    async with OpenRouterProvider(MODELS) as adapter:
        assert adapter._headers["Authorization"] == "Bearer or-from-env"
        assert adapter.name == "openrouter"
    assert adapter._client.is_closed, "the client the provider made is closed on exit"


async def test_models_of_other_providers_are_not_enough() -> None:
    with pytest.raises(ValueError, match="no model names the provider"):
        OpenRouterProvider([ModelSpec(name="m", provider="elsewhere", price=PRICE)], api_key=KEY)


async def test_a_client_passed_in_is_left_open() -> None:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer(200, completion())))
    adapter = OpenRouterProvider(MODELS, api_key=KEY, client=client)
    await adapter.aclose()
    assert not client.is_closed
    await client.aclose()


# --------------------------------------------------------------------------- answers


async def test_usage_breaks_cached_reads_and_cache_writes_out_of_the_prompt() -> None:
    usage = {
        "prompt_tokens": 1300,
        "completion_tokens": 60,
        "prompt_tokens_details": {"cached_tokens": 900, "cache_write_tokens": 300},
    }
    response = await call(answer(200, completion(usage=usage)))
    assert response.usage == Usage(
        input_tokens=100, output_tokens=60, cache_read_tokens=900, cache_write_tokens=300
    )


async def test_cache_counts_that_do_not_add_up_are_priced_high() -> None:
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 90, "cache_write_tokens": 40},
    }
    response = await call(answer(200, completion(usage=usage)))
    assert response.usage == Usage(input_tokens=100, output_tokens=5, cache_write_tokens=40)


async def test_content_given_as_parts_is_joined_and_null_content_is_empty() -> None:
    parts = [{"type": "text", "text": "Hel"}, {"type": "image_url"}, {"type": "text", "text": "lo"}]
    assert (await call(answer(200, completion(parts)))).text == "Hello"
    assert (await call(answer(200, completion(None, finish="length")))).text == ""


@pytest.mark.parametrize("body", [completion(finish="content_filter"), completion(refusal_message=True)])
async def test_a_filtered_or_refused_answer_is_a_billed_refusal(body: dict[str, Any]) -> None:
    if body.pop("refusal_message", False):
        body["choices"][0]["message"]["refusal"] = "I can't help with that."
    with pytest.raises(ProviderRefusalError) as caught:
        await call(answer(200, body))
    assert caught.value.usage == Usage(input_tokens=12, output_tokens=3)


async def test_an_error_inside_a_200_may_have_billed() -> None:
    body = {"id": "gen-2", "error": {"code": 502, "message": "upstream dropped", "metadata": {}}}
    with pytest.raises(ProviderConnectionLostError) as caught:
        await call(answer(200, body))
    assert caught.value.billing_ambiguous
    assert caught.value.retryable
    assert caught.value.usage is None, "no usage reported: the gateway keeps the worst case"


async def test_an_error_on_the_choice_keeps_the_usage_it_reports() -> None:
    body = completion(finish="error")
    body["choices"][0]["error"] = {"code": 429, "message": "slow down"}
    with pytest.raises(ProviderConnectionLostError) as caught:
        await call(answer(200, body))
    assert caught.value.usage == Usage(input_tokens=12, output_tokens=3)


@pytest.mark.parametrize(
    ("error_type", "expected"),
    [
        ("refusal", ProviderRefusalError),
        ("content_policy_violation", ProviderRefusalError),
        ("context_length_exceeded", ProviderValidationError),
        ("provider_overloaded", ProviderConnectionLostError),
    ],
)
async def test_typed_errors_inside_a_200_map_by_type(error_type: str, expected: type[ProviderError]) -> None:
    body = {"error": {"code": 400, "message": "x", "metadata": {"error_type": error_type}}}
    with pytest.raises(expected):
        await call(answer(200, body))


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[1, 2]", {"choices": []}, completion(usage={"prompt_tokens": 1})],
)
async def test_a_200_that_cannot_be_read_or_priced_may_have_billed(body: object) -> None:
    with pytest.raises(ProviderConnectionLostError):
        await call(answer(200, body))


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (400, {"code": 400, "message": "bad"}, ProviderValidationError),
        (401, {"code": 401, "message": "key"}, ProviderUnavailableError),
        (402, {"code": 402, "message": "credits"}, ProviderUnavailableError),
        (
            403,
            {"code": 403, "message": "budget", "metadata": {"limit_source": "x"}},
            ProviderUnavailableError,
        ),
        (403, {"code": 403, "message": "no", "metadata": {"error_type": "refusal"}}, ProviderRefusalError),
        (
            403,
            {"code": 403, "message": "flagged", "metadata": {"reasons": ["r"], "flagged_input": "..."}},
            ProviderRefusalError,
        ),
        (404, {"code": 404, "message": "model"}, ProviderUnavailableError),
        (408, {"code": 408, "message": "slow"}, ProviderTimeoutError),
        (429, {"code": 429, "message": "rate"}, ProviderRateLimitedError),
        (500, {"code": 500, "message": "oops"}, ProviderUnavailableError),
        (503, {"code": 503, "message": "no provider under max_price"}, ProviderUnavailableError),
        (307, None, ProviderUnavailableError),
    ],
)
async def test_status_errors_map_to_the_gateways_errors(
    status: int, error: dict[str, Any] | None, expected: type[ProviderError]
) -> None:
    with pytest.raises(ProviderError) as caught:
        await call(answer(status, {"error": error} if error else b""))
    assert type(caught.value) is expected
    assert KEY not in str(caught.value)
    if expected is ProviderRefusalError:
        assert caught.value.usage == Usage(input_tokens=0, output_tokens=0), "refused before any model: $0"
    else:
        assert caught.value.usage is None


async def test_a_long_error_message_is_cut_short() -> None:
    with pytest.raises(ProviderValidationError) as caught:
        await call(answer(400, {"error": {"code": 400, "message": "x" * 5000}}))
    assert len(str(caught.value)) < 400


@pytest.mark.parametrize(
    ("failure", "expected", "ambiguous"),
    [
        (httpx2.ConnectError("refused"), ProviderUnavailableError, False),
        (httpx2.ConnectTimeout("slow connect"), ProviderUnavailableError, False),
        (httpx2.PoolTimeout("no slot"), ProviderUnavailableError, False),
        (httpx2.ReadTimeout("slow answer"), ProviderTimeoutError, True),
        (httpx2.ReadError("reset"), ProviderConnectionLostError, True),
        (httpx2.RemoteProtocolError("cut"), ProviderConnectionLostError, True),
    ],
)
async def test_transport_failures_say_whether_the_call_may_have_billed(
    failure: Exception, expected: type[ProviderError], ambiguous: bool
) -> None:
    def fail(_: httpx2.Request) -> httpx2.Response:
        raise failure

    with pytest.raises(ProviderError) as caught:
        await call(fail)
    assert type(caught.value) is expected
    assert caught.value.billing_ambiguous is ambiguous


async def test_a_reported_cost_above_the_models_prices_is_logged() -> None:
    expensive = completion(usage={"prompt_tokens": 1_000_000, "completion_tokens": 0, "cost": 4.5})
    with capture_logs() as logs:
        await call(answer(200, expensive))
        await call(
            answer(200, completion(usage={"prompt_tokens": 1_000_000, "completion_tokens": 0, "cost": 3}))
        )
        for odd in ("n/a", True, None, [1], "Infinity"):
            await call(
                answer(200, completion(usage={"prompt_tokens": 10, "completion_tokens": 1, "cost": odd}))
            )
    warnings = [entry for entry in logs if entry["event"] == "openrouter_cost_above_card"]
    assert len(warnings) == 1, "a cost that cannot be read is ignored: the card prices the call"
    assert warnings[0]["reported_usd"] == "4.5"
    assert Decimal(warnings[0]["card_usd"]) == Decimal(3)


# --------------------------------------------------------------------------- prices


def listing(pricing: Mapping[str, Any], outputs: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": "acme/chat",
        "architecture": {"output_modalities": outputs if outputs is not None else ["text"]},
        "pricing": dict(pricing),
    }


def test_per_token_prices_become_prices_per_million_tokens() -> None:
    price = price_from_listing(
        listing(
            {
                "prompt": "0.000003",
                "completion": "0.000015",
                "input_cache_read": "0.0000003",
                "input_cache_write": "0.00000375",
                "input_cache_write_1h": "0.000006",
                "web_search": "0.01",
                "image": "0.001",
            }
        )
    )
    assert price == PRICE


def test_missing_cache_prices_are_priced_as_input() -> None:
    price = price_from_listing(listing({"prompt": "0.000001", "completion": "0.000002"}))
    assert price.cache_read_per_mtok == price.cache_write_per_mtok == price.input_per_mtok == Decimal(1)


def test_reasoning_dearer_than_output_raises_the_output_rate() -> None:
    price = price_from_listing(
        listing({"prompt": "0.000001", "completion": "0.000002", "internal_reasoning": "0.000005"})
    )
    assert price.output_per_mtok == Decimal(5)


def test_prices_finer_than_six_places_are_rounded_up() -> None:
    price = price_from_listing(listing({"prompt": "0.0000000333333", "completion": "0"}))
    assert price.input_per_mtok == Decimal("0.033334")
    assert price.output_per_mtok == Decimal(0)


def test_a_prompt_size_override_becomes_long_context_rates() -> None:
    price = price_from_listing(
        listing(
            {
                "prompt": "0.000002",
                "completion": "0.00001",
                "overrides": [
                    {"min_prompt_tokens": 272000, "prompt": "0.000004", "completion": "0.000015"},
                    {"min_prompt_tokens": 128000, "prompt": "0.000003"},
                ],
            }
        )
    )
    assert price.input_per_mtok == Decimal(2)
    assert price.long_context == LongContextPrice(
        above_input_tokens=127_999,
        input_per_mtok=Decimal(4),
        output_per_mtok=Decimal(15),
        cache_read_per_mtok=Decimal(4),
        cache_write_per_mtok=Decimal(4),
    ), "the earliest threshold with the dearest rates of every tier: never an under-count"


def test_an_override_without_a_prompt_size_may_apply_to_any_call() -> None:
    price = price_from_listing(
        listing(
            {
                "prompt": "0.000002",
                "completion": "0.00001",
                "overrides": [{"utc_start": "2026-01-01T00:00:00Z", "utc_end": "x", "prompt": "0.000003"}],
            }
        )
    )
    assert price.input_per_mtok == Decimal(3)
    assert price.long_context is None


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        (listing({"prompt": "-1", "completion": "-1"}), "variable prompt price"),
        (listing({"prompt": "0.000001", "completion": "0.000002"}, ["text", "image"]), "not text alone"),
        ({"id": "acme/chat", "pricing": {"prompt": "0", "completion": "0"}}, "not text alone"),
        (listing({"prompt": "0.000001"}), "no prompt or completion price"),
        (listing({"prompt": "0.000001", "completion": "0.000002", "request": "0.01"}), "request price"),
        (listing({"prompt": "0.000001", "completion": "0.000002", "new_fee": "1"}), "new_fee price"),
        (listing({"prompt": True, "completion": "0.000002"}), "not a number"),
        (listing({"prompt": "NaN", "completion": "0.000002"}), "not finite"),
        (listing({"prompt": "abc", "completion": "0.000002"}), "not a number"),
        (listing({"prompt": "0", "completion": "0", "overrides": {"bad": 1}}), "shape"),
        (listing({"prompt": "0", "completion": "0", "overrides": [{"surge": "2"}]}), "does not know"),
        (
            listing({"prompt": "0", "completion": "0", "overrides": [{"min_prompt_tokens": "9"}]}),
            "min_prompt",
        ),
        ({"id": "acme/chat", "architecture": {"output_modalities": ["text"]}}, "no prices"),
    ],
)
def test_a_model_whose_cost_cannot_be_bounded_is_refused(entry: dict[str, Any], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        price_from_listing(entry)


def test_a_zero_fee_of_an_unknown_kind_is_harmless() -> None:
    price_from_listing(listing({"prompt": "0.000001", "completion": "0.000002", "request": "0"}))


def model_list(*entries: dict[str, Any]) -> Handler:
    def handle(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/api/v1/models"
        assert "authorization" not in request.headers, "the model list needs no key"
        return httpx2.Response(200, json={"data": list(entries)})

    return handle


def named(model_id: str, **pricing: str) -> dict[str, Any]:
    return {**listing(pricing or {"prompt": "0.000003", "completion": "0.000015"}), "id": model_id}


async def test_models_are_priced_from_the_list_in_the_order_asked() -> None:
    handler = model_list(named("acme/a"), named("acme/b", prompt="0.000001", completion="0.000002"), {"x": 1})
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        specs = await openrouter_models(["acme/b", "acme/a"], client=client)
    assert [(s.name, s.provider, s.price.input_per_mtok) for s in specs] == [
        ("acme/b", "openrouter", Decimal(1)),
        ("acme/a", "openrouter", Decimal(3)),
    ]


async def test_every_model_that_cannot_be_priced_is_named_at_once() -> None:
    handler = model_list(named("acme/a"), named("acme/router", prompt="-1", completion="-1"))
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(UnpricedModelError) as caught:
            await openrouter_models(["acme/a", "acme/router", "acme/missing"], client=client)
    assert set(caught.value.problems) == {"acme/router", "acme/missing"}
    assert "not in OpenRouter's model list" in caught.value.problems["acme/missing"]


async def test_no_models_or_a_repeated_model_is_refused() -> None:
    with pytest.raises(ValueError, match="at least one"):
        await openrouter_models([])
    with pytest.raises(ValueError, match="more than once"):
        await openrouter_models(["acme/a", "acme/a"])


@pytest.mark.parametrize(
    "handler",
    [
        answer(500, {"error": {"code": 500}}),
        answer(200, b"<html>"),
        answer(200, {"models": []}),
        answer(200, [1, 2]),
    ],
)
async def test_an_unreadable_model_list_prices_nothing(handler: Handler) -> None:
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(ModelListUnavailableError):
            await openrouter_models(["acme/a"], client=client)


async def test_a_model_list_that_cannot_be_reached_prices_nothing() -> None:
    def fail(_: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(fail)) as client:
        with pytest.raises(ModelListUnavailableError, match="could not be read"):
            await openrouter_models(["acme/a"], client=client)


async def test_without_a_client_the_loader_opens_and_closes_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[httpx2.AsyncClient] = []
    real = httpx2.AsyncClient

    def client(**kwargs: Any) -> httpx2.AsyncClient:
        made.append(real(transport=httpx2.MockTransport(model_list(named("acme/a"))), **kwargs))
        return made[-1]

    monkeypatch.setattr(httpx2, "AsyncClient", client)
    specs = await openrouter_models(["acme/a"], base_url="https://openrouter.ai/api/v1/")
    assert [spec.name for spec in specs] == ["acme/a"]
    [owned] = made
    assert owned.is_closed


# --------------------------------------------------------------------------- with the gateway


async def test_the_gateway_falls_back_across_openrouter_models_and_bills_the_one_that_answered(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> None:
    def handle(request: httpx2.Request) -> httpx2.Response:
        if json.loads(request.content)["model"] == "acme/chat-large":
            return httpx2.Response(
                503, json={"error": {"code": 503, "message": "no provider under max_price"}}
            )
        return httpx2.Response(200, json=completion("From the small model."))

    adapter, seen = provider(handle)
    stack = build_gateway(
        db,
        redis,
        providers=[adapter],
        models=MODELS,
        tiers={"standard": ["acme/chat-large", "acme/chat-small"]},
        key_prefix=key_prefix,
    )
    try:
        response = await stack.gateway.complete(
            LLMRequest(
                tier="standard", messages=(Message(role="user", content="Hello"),), max_output_tokens=50
            )
        )
    finally:
        assert await stack.gateway.drain(timeout_s=1)
        await adapter._client.aclose()
    assert response.text == "From the small model."
    assert response.provider == "openrouter"
    assert [model for model, _ in response.attempts] == ["acme/chat-large", "acme/chat-small"]
    assert len(seen) == 2
    rows = await db_conn.fetch(
        "SELECT model, state, cost_usd FROM llm_cost_ledger ORDER BY occurred_at, model"
    )
    assert [(r["model"], r["state"]) for r in rows] == [
        ("acme/chat-large", "released"),
        ("acme/chat-small", "billed"),
    ]
    assert rows[1]["cost_usd"] == response.cost_usd == (Decimal(12) * 3 + Decimal(3) * 15) / 1_000_000
