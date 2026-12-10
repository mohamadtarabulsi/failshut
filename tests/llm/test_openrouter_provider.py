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
    ProviderRejectedAfterStartError,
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
    price_with_hosts,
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


def answer(status: int, body: object, headers: Mapping[str, str] | None = None) -> Handler:
    def handle(_: httpx2.Request) -> httpx2.Response:
        if isinstance(body, bytes):
            return httpx2.Response(status, content=body, headers=headers)
        return httpx2.Response(status, json=body, headers=headers)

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
    assert json.loads(sent.content) == {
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
        "provider": {
            "max_price": {"prompt": "3.000000001", "completion": "15.000000001", "request": "0"},
            "require_parameters": True,
        },
    }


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
    assert adapter._client.is_closed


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


async def test_cache_counts_equal_to_the_prompt_leave_no_plain_input() -> None:
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 40},
    }
    response = await call(answer(200, completion(usage=usage)))
    assert response.usage == Usage(
        input_tokens=0, output_tokens=5, cache_read_tokens=60, cache_write_tokens=40
    )


async def test_cache_counts_that_do_not_add_up_are_priced_on_top_of_the_prompt() -> None:
    usage = {
        "prompt_tokens": 100,
        "completion_tokens": 5,
        "prompt_tokens_details": {"cached_tokens": 90, "cache_write_tokens": 40},
    }
    response = await call(answer(200, completion(usage=usage)))
    assert response.usage == Usage(
        input_tokens=100, output_tokens=5, cache_read_tokens=90, cache_write_tokens=40
    )


async def test_content_given_as_parts_is_joined_and_other_content_is_empty() -> None:
    parts = [{"type": "text", "text": "Hel"}, {"type": "image_url"}, {"type": "text", "text": "lo"}]
    assert (await call(answer(200, completion(parts)))).text == "Hello"
    assert (await call(answer(200, completion(None)))).text == ""
    assert (await call(answer(200, completion(5)))).text == ""


async def test_an_answer_cut_off_at_the_ceiling_is_returned_and_logged() -> None:
    with capture_logs() as logs:
        response = await call(answer(200, completion("", finish="length")))
    assert response.text == ""
    [warning] = [entry for entry in logs if entry["event"] == "openrouter_output_ceiling_reached"]
    assert warning["model"] == "acme/chat-large"
    assert warning["output_tokens"] == 3


@pytest.mark.parametrize("body", [completion(finish="content_filter"), completion(refusal_message=True)])
async def test_a_filtered_or_refused_answer_is_a_billed_refusal(body: dict[str, Any]) -> None:
    if body.pop("refusal_message", False):
        body["choices"][0]["message"]["refusal"] = "I can't help with that."
    body["usage"]["cost"] = "0.002"
    with pytest.raises(ProviderRefusalError) as caught:
        await call(answer(200, body))
    assert caught.value.usage == Usage(input_tokens=12, output_tokens=3)
    assert caught.value.billed_usd == Decimal("0.002")


async def test_an_error_inside_a_200_may_have_billed() -> None:
    body = {"id": "gen-2", "error": {"code": 502, "message": "upstream dropped", "metadata": {}}}
    with pytest.raises(ProviderConnectionLostError) as caught:
        await call(answer(200, body))
    assert caught.value.billing_ambiguous
    assert caught.value.retryable
    assert caught.value.usage is None


async def test_an_error_on_the_choice_keeps_the_usage_and_charge_it_reports() -> None:
    body = completion(finish="error", usage={"prompt_tokens": 12, "completion_tokens": 3, "cost": 0.01})
    body["choices"][0]["error"] = {"code": 429, "message": "slow down"}
    with pytest.raises(ProviderConnectionLostError, match="slow down") as caught:
        await call(answer(200, body))
    assert caught.value.usage == Usage(input_tokens=12, output_tokens=3)
    assert caught.value.billed_usd == Decimal("0.01")


async def test_an_error_on_the_choice_counts_even_when_it_finished_normally() -> None:
    body = completion()
    body["choices"][0]["error"] = {"message": "choice said no", "metadata": {"error_type": "refusal"}}
    with pytest.raises(ProviderRefusalError, match="choice said no"):
        await call(answer(200, body))


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"error_type": "refusal"}, ProviderRefusalError),
        ({"error_type": "content_policy_violation"}, ProviderRefusalError),
        ({"reasons": ["r"], "flagged_input": "..."}, ProviderRefusalError),
        ({"patterns": ["p"]}, ProviderRefusalError),
        ({"error_type": "context_length_exceeded"}, ProviderRejectedAfterStartError),
        ({"error_type": "invalid_request"}, ProviderRejectedAfterStartError),
        ({"error_type": "provider_overloaded"}, ProviderConnectionLostError),
    ],
)
async def test_typed_errors_inside_a_200_may_all_have_billed(
    metadata: dict[str, Any], expected: type[ProviderError]
) -> None:
    body = {"error": {"code": 400, "message": "x", "metadata": metadata}}
    with pytest.raises(ProviderError) as caught:
        await call(answer(200, body))
    assert type(caught.value) is expected
    assert caught.value.billing_ambiguous, "a host had the request"
    assert caught.value.usage is None


async def test_a_late_rejection_is_not_retried_and_spares_the_breaker() -> None:
    assert not ProviderRejectedAfterStartError.retryable
    assert issubclass(ProviderRejectedAfterStartError, ProviderValidationError)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[1, 2]",
        {"choices": []},
        completion(usage={"prompt_tokens": 1}),
        completion(usage={"prompt_tokens": 12, "completion_tokens": -1}),
        completion(usage={"prompt_tokens": True, "completion_tokens": 3}),
    ],
)
async def test_a_200_that_cannot_be_read_or_priced_may_have_billed(body: object) -> None:
    with pytest.raises(ProviderConnectionLostError):
        await call(answer(200, body))


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (299, {"code": 299, "message": "odd"}, ProviderValidationError),
        (300, None, ProviderUnavailableError),
        (307, None, ProviderUnavailableError),
        (399, None, ProviderUnavailableError),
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
            {"code": 403, "message": "f", "metadata": {"error_type": "content_policy_violation"}},
            ProviderRefusalError,
        ),
        (404, {"code": 404, "message": "model"}, ProviderUnavailableError),
        (408, {"code": 408, "message": "slow"}, ProviderTimeoutError),
        (429, {"code": 429, "message": "rate"}, ProviderRateLimitedError),
        (499, {"code": 499, "message": "odd"}, ProviderValidationError),
        (500, {"code": 500, "message": "oops"}, ProviderUnavailableError),
        (502, {"code": 502, "message": "late", "metadata": {"error_type": "timeout"}}, ProviderTimeoutError),
        (503, {"code": 503, "message": "no provider under max_price"}, ProviderUnavailableError),
        (504, {"code": 504, "message": "provider timed out"}, ProviderTimeoutError),
    ],
)
async def test_status_errors_map_to_the_gateways_errors(
    status: int, error: dict[str, Any] | None, expected: type[ProviderError]
) -> None:
    with pytest.raises(ProviderError) as caught:
        await call(answer(status, {"error": error} if error else b""))
    assert type(caught.value) is expected
    assert KEY not in str(caught.value)
    assert caught.value.usage is None, "only moderation and guardrails are known to cost nothing"


@pytest.mark.parametrize(
    "metadata", [{"reasons": ["harassment"], "flagged_input": "..."}, {"patterns": ["ignore all previous"]}]
)
async def test_moderation_and_guardrail_blocks_are_free_refusals(metadata: dict[str, Any]) -> None:
    with pytest.raises(ProviderRefusalError) as caught:
        await call(answer(403, {"error": {"code": 403, "message": "blocked", "metadata": metadata}}))
    assert caught.value.usage == Usage(input_tokens=0, output_tokens=0)


@pytest.mark.parametrize(("length", "cut"), [(300, False), (301, True)])
async def test_a_long_error_message_is_cut_short(length: int, cut: bool) -> None:
    with pytest.raises(ProviderValidationError) as caught:
        await call(answer(400, {"error": {"code": 400, "message": "x" * length}}))
    assert str(caught.value) == "OpenRouter 400: " + "x" * min(length, 300) + ("..." if cut else "")


async def test_a_status_without_a_message_uses_the_reason_phrase() -> None:
    with pytest.raises(ProviderTimeoutError, match="OpenRouter 504: Gateway Timeout"):
        await call(answer(504, b""))


async def test_every_failure_is_logged_with_what_openrouter_said() -> None:
    with capture_logs() as logs, pytest.raises(ProviderUnavailableError):
        await call(answer(401, {"error": {"code": 401, "message": "User not found."}}))
    [entry] = [entry for entry in logs if entry["event"] == "openrouter_error"]
    assert entry["model"] == "acme/chat-large"
    assert entry["error"] == "ProviderUnavailableError"
    assert entry["detail"] == "OpenRouter 401: User not found."
    assert KEY not in json.dumps(logs)


@pytest.mark.parametrize(
    ("failure", "expected", "ambiguous"),
    [
        (httpx2.ConnectError("refused"), ProviderUnavailableError, False),
        (httpx2.ConnectTimeout("slow connect"), ProviderUnavailableError, False),
        (httpx2.PoolTimeout("no slot"), ProviderUnavailableError, False),
        (httpx2.ReadTimeout("slow answer"), ProviderTimeoutError, True),
        (httpx2.ReadError("reset"), ProviderConnectionLostError, True),
        (httpx2.RemoteProtocolError("cut"), ProviderConnectionLostError, True),
        (httpx2.DecodingError("bad gzip"), ProviderConnectionLostError, True),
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


async def test_a_body_that_will_not_decode_may_have_billed() -> None:
    handler = answer(200, b"not gzip at all", headers={"content-encoding": "gzip"})
    with pytest.raises(ProviderConnectionLostError):
        await call(handler)


@pytest.mark.parametrize(
    ("usage", "billed"),
    [
        ({"cost": 4.5}, Decimal("4.5")),
        ({"cost": "0.25"}, Decimal("0.25")),
        ({"cost": 3}, Decimal(3)),
        ({"cost": "n/a"}, None),
        ({"cost": True}, None),
        ({"cost": None}, None),
        ({"cost": [1]}, None),
        ({"cost": "Infinity"}, None),
        ({"cost": -1}, None),
        ({}, None),
        ({"cost": 0.95, "is_byok": True, "cost_details": {"upstream_inference_cost": 19}}, Decimal("19.95")),
        ({"cost": 0.95, "is_byok": True, "cost_details": {"upstream_inference_cost": None}}, Decimal("0.95")),
        ({"cost": 0.95, "is_byok": True, "cost_details": "x"}, Decimal("0.95")),
        ({"cost": 0.95, "is_byok": False, "cost_details": {"upstream_inference_cost": 19}}, Decimal("0.95")),
        ({"cost": None, "is_byok": True, "cost_details": {"upstream_inference_cost": 19}}, None),
    ],
)
async def test_the_reported_charge_is_passed_to_the_gateway(
    usage: dict[str, Any], billed: Decimal | None
) -> None:
    response = await call(
        answer(200, completion(usage={"prompt_tokens": 10, "completion_tokens": 1, **usage}))
    )
    assert response.billed_usd == billed


# --------------------------------------------------------------------------- prices


def listing(pricing: Mapping[str, Any], outputs: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "id": "acme/chat",
        "architecture": {"output_modalities": outputs if outputs is not None else ["text"]},
        "supported_parameters": ["max_tokens", "temperature"],
        "endpoints": ["/api/v1/chat/completions", "/api/v1/responses"],
        "pricing": dict(pricing),
        **extra,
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
                "discount": 0.2,
            }
        )
    )
    assert price == PRICE


def test_missing_cache_prices_are_priced_as_input() -> None:
    price = price_from_listing(listing({"prompt": "0.000001", "completion": "0.000002"}))
    assert price.cache_read_per_mtok == price.cache_write_per_mtok == price.input_per_mtok == Decimal(1)


def test_the_one_hour_write_price_is_used_when_it_is_the_only_one() -> None:
    price = price_from_listing(
        listing({"prompt": "0.000001", "completion": "0.000002", "input_cache_write_1h": "0.000002"})
    )
    assert price.cache_write_per_mtok == Decimal(2)


@pytest.mark.parametrize(
    ("write", "expected"),
    [("0.0000000833333333333333", Decimal("1.583334")), ("0.0000015", Decimal("1.5"))],
)
def test_a_write_price_below_input_is_a_storage_fee_on_top_of_input(write: str, expected: Decimal) -> None:
    price = price_from_listing(
        listing({"prompt": "0.0000015", "completion": "0.000009", "input_cache_write": write})
    )
    assert price.cache_write_per_mtok == expected


def test_a_storage_fee_also_lands_on_top_of_an_override_input_price() -> None:
    price = price_from_listing(
        listing(
            {
                "prompt": "0.000001",
                "completion": "0.000002",
                "input_cache_write": "0.0000000833333333333333",
                "overrides": [{"min_prompt_tokens": 200000, "prompt": "0.000003"}],
            }
        )
    )
    assert price.cache_write_per_mtok == Decimal("1.083334")
    long = price.long_context
    assert long is not None
    assert long.cache_write_per_mtok == Decimal("3.083334")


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
    ), "the earliest threshold with the dearest rates of every tier"


@pytest.mark.parametrize("minimum", [None, 0, 1])
def test_an_override_that_can_apply_to_any_call_raises_the_base_rates(minimum: int | None) -> None:
    override: dict[str, Any] = {"utc_start": "2026-01-01T00:00:00Z", "utc_end": "x", "prompt": "0.000003"}
    if minimum is not None:
        override["min_prompt_tokens"] = minimum
    price = price_from_listing(
        listing({"prompt": "0.000002", "completion": "0.00001", "overrides": [override]})
    )
    assert price.input_per_mtok == Decimal(3)
    assert price.long_context is None


def test_an_override_from_two_prompt_tokens_starts_above_one() -> None:
    price = price_from_listing(
        listing(
            {
                "prompt": "0.000002",
                "completion": "0.00001",
                "overrides": [{"min_prompt_tokens": 2, "prompt": "0.000003"}],
            }
        )
    )
    long = price.long_context
    assert long is not None
    assert long.above_input_tokens == 1


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        (listing({"prompt": "-1", "completion": "-1"}), "variable prompt price"),
        (listing({"prompt": "0.000001", "completion": "0.000002"}, ["text", "image"]), "not text alone"),
        ({"id": "acme/chat", "pricing": {"prompt": "0", "completion": "0"}}, "not text alone"),
        (
            listing({"prompt": "0", "completion": "0"}, endpoints=["/api/v1/batches"]),
            "not on chat completions",
        ),
        (listing({"prompt": "0", "completion": "0"}, supported_parameters=["tools"]), "max_tokens"),
        (listing({"prompt": "0", "completion": "0"}, supported_parameters=None), "max_tokens"),
        (listing({"prompt": "0.000001"}), "no prompt or completion price"),
        (listing({"prompt": "0.000001", "completion": "0.000002", "request": "0.01"}), "request price"),
        (listing({"prompt": "0.000001", "completion": "0.000002", "new_fee": "1"}), "new_fee price"),
        (listing({"prompt": True, "completion": "0.000002"}), "not a number"),
        (listing({"prompt": None, "completion": "0.000002"}), "not a number"),
        (listing({"prompt": "NaN", "completion": "0.000002"}), "not finite"),
        (listing({"prompt": "abc", "completion": "0.000002"}), "not a number"),
        (listing({"prompt": "0", "completion": "0", "overrides": {"bad": 1}}), "shape"),
        (listing({"prompt": "0", "completion": "0", "overrides": [{"surge": "2"}]}), "does not know"),
        (
            listing({"prompt": "0", "completion": "0", "overrides": [{"min_prompt_tokens": "9"}]}),
            "min_prompt",
        ),
        (listing({"prompt": "0", "completion": "0", "overrides": [{"min_prompt_tokens": -1}]}), "min_prompt"),
        (
            listing({"prompt": "0", "completion": "0", "overrides": [{"min_prompt_tokens": True}]}),
            "min_prompt",
        ),
        (
            listing(
                {"prompt": "0.000001", "completion": "0.000001", "web_search": "0.005"}, id="perplexity/sonar"
            ),
            "searches the web",
        ),
        (
            listing(
                {"prompt": "0.000001", "completion": "0.000001", "web_search": "0.005"},
                id="~perplexity/sonar",
            ),
            "searches the web",
        ),
        ({**listing({}), "pricing": None}, "no prices"),
    ],
)
def test_a_model_whose_cost_cannot_be_bounded_is_refused(entry: dict[str, Any], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        price_from_listing(entry)


@pytest.mark.parametrize(
    "entry",
    [
        listing({"prompt": "0.000001", "completion": "0.000002", "request": "0"}),
        listing({"prompt": "0.000001", "completion": "0.000002"}, id="perplexity/free-text"),
        listing({"prompt": "0.000001", "completion": "0.000002", "web_search": "0"}, id="perplexity/x"),
        {
            k: v
            for k, v in listing({"prompt": "0.000001", "completion": "0.000002"}).items()
            if k != "endpoints"
        },
        listing({"prompt": "0.000001", "completion": "0.000002"}, id=None),
    ],
)
def test_harmless_listings_are_priced(entry: dict[str, Any]) -> None:
    assert price_from_listing(entry).input_per_mtok == Decimal(1)


# --------------------------------------------------------------------------- hosts


PRICE_FIELDS = {
    "prompt": "0.000003",
    "completion": "0.000015",
    "input_cache_read": "0.0000003",
    "input_cache_write": "0.00000375",
}


def host(name: str = "Host", **pricing: Any) -> dict[str, Any]:
    return {"provider_name": name, "pricing": {**PRICE_FIELDS, **pricing}}


def test_a_host_under_the_cap_with_dearer_cache_rates_raises_them() -> None:
    hosts = [
        host("Cheap", prompt="0.000003", completion="0.000015", input_cache_read="0.0000003"),
        host(
            "Dear cache", prompt="0.000002", completion="0.00001", input_cache_read="0.0000013", discount=0.3
        ),
    ]
    price = price_with_hosts(PRICE, hosts)
    assert price.cache_read_per_mtok == Decimal("1.3")
    assert (price.input_per_mtok, price.output_per_mtok) == (Decimal(3), Decimal(15))


@pytest.mark.parametrize(
    "dear",
    [
        host("Over prompt", prompt="0.0000030000000011", completion="0.000015", input_cache_read="0.00001"),
        host(
            "Over completion", prompt="0.000003", completion="0.0000150000000011", input_cache_read="0.00001"
        ),
        host(
            "Per request",
            prompt="0.000003",
            completion="0.000015",
            request="0.01",
            input_cache_read="0.00001",
        ),
    ],
)
def test_a_host_over_the_cap_cannot_serve_a_call_and_does_not_count(dear: dict[str, Any]) -> None:
    assert price_with_hosts(PRICE, [host(), dear]) == PRICE


def test_a_host_within_the_slack_counts() -> None:
    near = host(
        "Near", prompt="0.000003000000001", completion="0.000015000000001", input_cache_read="0.00001"
    )
    assert price_with_hosts(PRICE, [near]).cache_read_per_mtok == Decimal(10)


def test_a_host_whose_override_raises_the_cap_lets_dearer_hosts_in() -> None:
    model = price_from_listing(listing({"prompt": "0.00000012", "completion": "0.00000048"}))
    peak = host(
        "Peak hours",
        prompt="0.00000009",
        completion="0.00000036",
        overrides=[{"utc_start": 0, "utc_end": 1400, "prompt": "0.00000018", "completion": "0.00000072"}],
    )
    pricier = host("Pricier", prompt="0.00000015", completion="0.0000006", input_cache_read="0.0000005")
    price = price_with_hosts(model, [peak, pricier])
    assert (price.input_per_mtok, price.output_per_mtok) == (Decimal("0.18"), Decimal("0.72"))
    assert price.cache_read_per_mtok == Decimal("0.5")


def test_hosts_long_context_rates_merge_from_the_smallest_threshold() -> None:
    model = price_from_listing(
        listing(
            {
                "prompt": "0.000002",
                "completion": "0.00001",
                "overrides": [{"min_prompt_tokens": 272000, "prompt": "0.000004"}],
            }
        )
    )
    early = host(
        "Early",
        prompt="0.000002",
        completion="0.00001",
        overrides=[{"min_prompt_tokens": 128000, "prompt": "0.000003", "completion": "0.00002"}],
    )
    plain = host("Plain", prompt="0.000002", completion="0.00001")
    price = price_with_hosts(model, [early, plain])
    assert price.long_context == LongContextPrice(
        above_input_tokens=127_999,
        input_per_mtok=Decimal(4),
        output_per_mtok=Decimal(20),
        cache_read_per_mtok=Decimal(4),
        cache_write_per_mtok=Decimal(4),
    )


@pytest.mark.parametrize(
    ("hosts", "reason"),
    [
        ([], "no hosts listed"),
        (["nonsense"], "host described as"),
        ([{"provider_name": "Bare"}], "Bare, which has no prices"),
        (
            [{"provider_name": "Half", "pricing": {"prompt": "0"}}],
            "Half, which has no prompt or completion price",
        ),
        ([host("Odd", prompt="x", completion="0")], "Odd, which has a prompt price that is not a number"),
        (
            [{"pricing": {"prompt": "0", "completion": "0", "new_fee": "1"}}],
            "an unnamed host, which has a new_fee",
        ),
    ],
)
def test_hosts_that_cannot_be_priced_refuse_the_model(hosts: list[Any], reason: str) -> None:
    with pytest.raises(ValueError, match=reason):
        price_with_hosts(PRICE, hosts)


def test_an_unknown_fee_on_a_host_no_call_can_reach_is_harmless() -> None:
    unreachable = host("Dear", prompt="0.00001", completion="0.00001", new_fee="1")
    assert price_with_hosts(PRICE, [host(), unreachable]) == PRICE


# --------------------------------------------------------------------------- the loader


def named(model_id: str, **pricing: str) -> dict[str, Any]:
    return listing(pricing or {"prompt": "0.000003", "completion": "0.000015"}, id=model_id)


def catalog(*entries: dict[str, Any], hosts: Mapping[str, Any] | None = None) -> Handler:
    by_id = {entry.get("id"): entry for entry in entries if isinstance(entry, Mapping)}

    def handle(request: httpx2.Request) -> httpx2.Response:
        assert "authorization" not in request.headers, "the lists need no key"
        path = request.url.path
        if path == "/api/v1/models":
            return httpx2.Response(200, json={"data": list(entries)})
        model = path.removeprefix("/api/v1/models/").removesuffix("/endpoints")
        listed = (hosts or {}).get(model)
        if listed is None:
            listed = [{"provider_name": "Only", "pricing": by_id[model]["pricing"]}]
        return httpx2.Response(200, json={"data": {"id": model, "endpoints": listed}})

    return handle


async def test_models_are_priced_from_the_lists_in_the_order_asked() -> None:
    handler = catalog(
        named("acme/a"),
        named("acme/b", prompt="0.000001", completion="0.000002"),
        {"x": 1},
        hosts={"acme/a": [host(), host("Dear cache", input_cache_read="0.000002")]},
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        specs = await openrouter_models(["acme/b", "acme/a"], client=client)
    assert [(s.name, s.provider, s.price.input_per_mtok, s.price.cache_read_per_mtok) for s in specs] == [
        ("acme/b", "openrouter", Decimal(1), Decimal(1)),
        ("acme/a", "openrouter", Decimal(3), Decimal(3)),
    ]


async def test_every_model_that_cannot_be_priced_is_named_at_once() -> None:
    handler = catalog(
        named("acme/a"),
        named("acme/router", prompt="-1", completion="-1"),
        named("acme/alias"),
        hosts={"acme/alias": []},
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(UnpricedModelError) as caught:
            await openrouter_models(["acme/a", "acme/router", "acme/missing", "acme/alias"], client=client)
    assert set(caught.value.problems) == {"acme/router", "acme/missing", "acme/alias"}
    assert "not in OpenRouter's model list" in caught.value.problems["acme/missing"]
    assert "no hosts listed" in caught.value.problems["acme/alias"]


async def test_no_models_or_a_repeated_model_is_refused() -> None:
    with pytest.raises(ValueError, match="at least one"):
        await openrouter_models([])
    with pytest.raises(ValueError, match="more than once"):
        await openrouter_models(["acme/a", "acme/a"])


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (answer(500, {"data": [named("acme/a")]}), "answered 500"),
        (answer(200, b"<html>"), "expected shape"),
        (answer(200, {"models": []}), "expected shape"),
        (answer(200, [1, 2]), "expected shape"),
    ],
)
async def test_an_unreadable_model_list_prices_nothing(handler: Handler, reason: str) -> None:
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        with pytest.raises(ModelListUnavailableError, match=reason):
            await openrouter_models(["acme/a"], client=client)


@pytest.mark.parametrize(
    ("hosts_reply", "reason"),
    [
        (httpx2.Response(503, json={"data": {"endpoints": []}}), "hosts for acme/a answered 503"),
        (
            httpx2.Response(200, json={"data": {"endpoints": "none"}}),
            "hosts for acme/a is not in the expected shape",
        ),
        (httpx2.Response(200, json={"data": []}), "expected shape"),
    ],
)
async def test_an_unreadable_list_of_hosts_prices_nothing(hosts_reply: httpx2.Response, reason: str) -> None:
    listing_reply = catalog(named("acme/a"))

    def handle(request: httpx2.Request) -> httpx2.Response:
        return hosts_reply if request.url.path.endswith("/endpoints") else listing_reply(request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
        with pytest.raises(ModelListUnavailableError, match=reason):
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
        made.append(real(transport=httpx2.MockTransport(catalog(named("acme/a"))), **kwargs))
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
        return httpx2.Response(
            200,
            json=completion(
                "From the small model.", usage={"prompt_tokens": 12, "completion_tokens": 3, "cost": 0.5}
            ),
        )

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
    assert [(r["model"], r["state"], r["cost_usd"]) for r in rows] == [
        ("acme/chat-large", "released", Decimal(0)),
        ("acme/chat-small", "billed", Decimal("0.5")),
    ], "the charge OpenRouter reported is above the prices, so it is what the ledger holds"
    assert response.cost_usd == Decimal("0.5")
