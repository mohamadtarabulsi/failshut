"""The optional Anthropic adapter, driven through a mock HTTP transport (no network, no key)."""

import json
from collections.abc import Callable

import anthropic
import httpx2
import pytest

from failclosed.llm.errors import (
    ProviderConnectionLostError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRefusalError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderValidationError,
)
from failclosed.llm.providers.anthropic import AnthropicProvider, anthropic_enabled
from failclosed.llm.types import Message, ProviderRequest, Usage

REQUEST = ProviderRequest(
    request_id="req-00000001",
    model="test-model",
    system=({"type": "text", "text": "Be brief.", "cache_control": {"type": "ephemeral"}},),
    messages=(Message(role="user", content="Hello"),),
    max_output_tokens=64,
    timeout_s=5.0,
)


def provider(
    handler: Callable[[httpx2.Request], httpx2.Response],
) -> tuple[AnthropicProvider, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def record(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return handler(request)

    client = anthropic.AsyncAnthropic(
        api_key="placeholder",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(record)),
    )
    return AnthropicProvider(client=client), seen


def message(stop_reason: str = "end_turn", text: str = "Hi.") -> dict[str, object]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "test-model",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 12,
            "output_tokens": 3,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 0,
        },
    }


def test_disabled_unless_switched_on() -> None:
    assert not anthropic_enabled({})
    assert anthropic_enabled({"FAILCLOSED_ANTHROPIC_ENABLED": "1"})
    with pytest.raises(RuntimeError, match="FAILCLOSED_ANTHROPIC_ENABLED"):
        AnthropicProvider()


async def test_success_maps_text_and_cache_usage_and_sends_the_cache_marker() -> None:
    adapter, seen = provider(lambda _: httpx2.Response(200, json=message()))
    response = await adapter.complete(REQUEST)
    assert response.text == "Hi."
    assert (response.usage.input_tokens, response.usage.cache_read_tokens) == (12, 100)
    body = json.loads(seen[0].content)
    assert body["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["max_tokens"] == 64
    assert len(seen) == 1, "the gateway owns retries; the SDK must not retry"


async def test_refusal_is_its_own_error_and_carries_the_billed_usage() -> None:
    adapter, _ = provider(lambda _: httpx2.Response(200, json=message(stop_reason="refusal", text="")))
    with pytest.raises(ProviderRefusalError) as info:
        await adapter.complete(REQUEST)
    assert info.value.usage == Usage(input_tokens=12, output_tokens=3, cache_read_tokens=100)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (400, ProviderValidationError),
        (401, ProviderUnavailableError),
        (404, ProviderUnavailableError),
        (422, ProviderValidationError),
        (429, ProviderRateLimitedError),
        (500, ProviderUnavailableError),
        (529, ProviderUnavailableError),
    ],
)
async def test_http_errors_map_to_provider_errors(status: int, expected: type[ProviderError]) -> None:
    error = {"type": "error", "error": {"type": "test_error", "message": "test"}}
    adapter, seen = provider(lambda _: httpx2.Response(status, json=error))
    with pytest.raises(expected):
        await adapter.complete(REQUEST)
    assert len(seen) == 1


async def test_transport_timeout_and_connection_failure_map() -> None:
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    def refused(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    def dropped(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.RemoteProtocolError("peer closed the connection mid-response", request=request)

    with pytest.raises(ProviderTimeoutError):
        await provider(timeout)[0].complete(REQUEST)
    with pytest.raises(ProviderUnavailableError) as never_sent:
        await provider(refused)[0].complete(REQUEST)
    assert not never_sent.value.billing_ambiguous, "no connection was made: nothing was billed"
    with pytest.raises(ProviderConnectionLostError) as lost:
        await provider(dropped)[0].complete(REQUEST)
    assert lost.value.billing_ambiguous, "the request may have been sent: it may have billed"
