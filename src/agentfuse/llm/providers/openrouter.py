"""OpenRouter adapter: one API key, any model OpenRouter lists, each priced before it is called.

OpenRouter (``openrouter.ai``) serves models from many vendors behind one chat-completions
endpoint. This adapter sends the gateway's requests there. The key comes from
``OPENROUTER_API_KEY`` or ``api_key=``; nothing here stores or logs it. Unlike the Anthropic
adapter it has no enable switch: that SDK also finds sign-in profiles on disk, while this
adapter reads the one named key, and only when your code builds it.

Choices that keep the gateway's accounting honest:

* A model is called only with a price, as everywhere in the gateway.
  :func:`openrouter_models` reads the prices from OpenRouter's public model list and refuses
  a model whose worst case cannot be bounded: a router with a variable price, a fee per
  request, a model that answers with images or audio, or a price field this adapter does
  not know. A :class:`~agentfuse.llm.router.ModelSpec` with prices you set works too.
* Each call sends its model's prices as ``provider.max_price``, so OpenRouter only routes it
  to an upstream provider that charges at most that; when none does, the call fails
  instead of costing more than the ledger records. A model with long-context rates sends
  its base rates: a long prompt is then either refused or billed at the long-context rates,
  which the ledger applies.
* ``max_tokens`` is the request's output ceiling. On most providers it covers reasoning
  tokens too. Where one bills reasoning beyond it, the ledger still records the usage the
  response reports, so the record stays exact even when the reservation was short.
* One ``model`` per request and no retries: the gateway owns retries and fallback, so one
  gateway attempt is one billable request for the model it priced.
* An error inside a ``200`` response means an upstream provider had accepted the request,
  so it may have billed. It maps to an error the gateway records at the worst case, or at
  the usage the body reports.
* The ``cost`` OpenRouter reports is compared with the price of the same usage at the
  model's rates; a higher reported cost is logged as ``openrouter_cost_above_card``.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from types import TracebackType
from typing import Any, Self

import httpx2
import structlog

from agentfuse.llm.errors import (
    ProviderConnectionLostError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRefusalError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderValidationError,
)
from agentfuse.llm.pricing import LongContextPrice, ModelPrice, cost_usd
from agentfuse.llm.router import ModelSpec
from agentfuse.llm.types import ProviderRequest, ProviderResponse, Usage

logger = structlog.get_logger(__name__)

PROVIDER_NAME = "openrouter"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
API_KEY_ENV = "OPENROUTER_API_KEY"

_PER_MILLION = Decimal(1_000_000)
_PRICE_STEP = Decimal("0.000001")  # the precision a ModelPrice carries
_MAX_MESSAGE_CHARS = 300

# Price fields for inputs this adapter never sends (images, audio) and a feature it never
# turns on (web search): their rates cannot apply to its calls.
_UNUSED_FIELDS = frozenset({"image", "audio", "input_audio_cache", "web_search"})
_TOKEN_FIELDS = frozenset(
    {
        "prompt",
        "completion",
        "input_cache_read",
        "input_cache_write",
        "input_cache_write_1h",
        "internal_reasoning",
    }
)
_OVERRIDE_FIELDS = _TOKEN_FIELDS | _UNUSED_FIELDS | {"min_prompt_tokens", "utc_start", "utc_end"}

# Typed errors that say the request itself was wrong.
_REQUEST_ERRORS = frozenset(
    {
        "context_length_exceeded",
        "invalid_request",
        "invalid_prompt",
        "string_too_long",
        "payload_too_large",
        "unprocessable",
    }
)
_REFUSAL_ERRORS = frozenset({"refusal", "content_policy_violation"})


class UnpricedModelError(ValueError):
    """Some requested models cannot be called: unknown to OpenRouter, or their cost is unbounded."""

    def __init__(self, problems: Mapping[str, str]) -> None:
        """Create the error.

        Args:
            problems: Model id -> why it cannot be priced.
        """
        detail = "; ".join(f"{model}: {why}" for model, why in sorted(problems.items()))
        super().__init__(f"cannot price these OpenRouter models: {detail}")
        self.problems = dict(problems)


class ModelListUnavailableError(RuntimeError):
    """OpenRouter's model list could not be read, so no model can be priced from it."""


# --------------------------------------------------------------------------- prices


def _decimal(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        # One error type for every listing that cannot be priced, whatever is wrong with it.
        raise ValueError(f"has a {field} price that is not a number: {value!r}")  # noqa: TRY004
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"has a {field} price that is not a number: {value!r}") from None
    if not number.is_finite():
        raise ValueError(f"has a {field} price that is not finite: {value!r}")
    if number < 0:
        raise ValueError(f"has a variable {field} price ({value!r}), so its cost cannot be bounded")
    return number


def _per_mtok(fields: Mapping[str, Any], field: str) -> Decimal | None:
    """The field's price per million tokens, rounded up to six places; ``None`` if absent."""
    if field not in fields:
        return None
    per_token = _decimal(fields[field], field)
    return (per_token * _PER_MILLION).quantize(_PRICE_STEP, rounding=ROUND_CEILING)


def _card(fields: Mapping[str, Any]) -> dict[str, Decimal]:
    """The four rates a ModelPrice holds, each the dearest the fields allow for our calls."""
    prompt = _per_mtok(fields, "prompt")
    completion = _per_mtok(fields, "completion")
    if prompt is None or completion is None:
        raise ValueError("has no prompt or completion price")
    reasoning = _per_mtok(fields, "internal_reasoning")
    cache_read = _per_mtok(fields, "input_cache_read")
    cache_write = _per_mtok(fields, "input_cache_write")
    if cache_write is None:
        cache_write = _per_mtok(fields, "input_cache_write_1h")
    return {
        "input_per_mtok": prompt,
        # Reasoning tokens are billed as output; price output at the dearer of the two.
        "output_per_mtok": completion if reasoning is None else max(completion, reasoning),
        # A model without a cache price is not cheaper on cached tokens: price them as input.
        "cache_read_per_mtok": prompt if cache_read is None else cache_read,
        "cache_write_per_mtok": prompt if cache_write is None else cache_write,
    }


def _dearest(left: dict[str, Decimal], right: dict[str, Decimal]) -> dict[str, Decimal]:
    return {rate: max(left[rate], right[rate]) for rate in left}


def _refuse_unbounded_fields(pricing: Mapping[str, Any]) -> None:
    for field, value in pricing.items():
        if field in _TOKEN_FIELDS or field in _UNUSED_FIELDS or field == "overrides":
            continue
        # A fee per request or per image or audio output, or a field this adapter does not
        # know: harmless only when it is zero.
        if _decimal(value, field) != 0:
            raise ValueError(f"has a {field} price this adapter cannot bound")


def _overrides(pricing: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = pricing.get("overrides", [])
    if not isinstance(raw, list) or not all(isinstance(item, Mapping) for item in raw):
        raise ValueError("has price overrides in a shape this adapter does not know")
    for override in raw:
        unknown = sorted(set(override) - _OVERRIDE_FIELDS)
        if unknown:
            raise ValueError(f"has price overrides with fields this adapter does not know: {unknown}")
    return raw


def _threshold(override: Mapping[str, Any]) -> int | None:
    """The prompt size above which a long-context override applies; ``None`` if it always may."""
    minimum = override.get("min_prompt_tokens")
    if minimum is None:
        return None
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 0:
        raise ValueError(f"has a price override with min_prompt_tokens {minimum!r}")
    return minimum - 1 if minimum > 1 else None


def price_from_listing(entry: Mapping[str, Any]) -> ModelPrice:
    """Turn one entry of OpenRouter's model list into rates whose worst case is bounded.

    Each rate is the dearest one that can apply to this adapter's calls. An override that
    starts at a prompt size becomes the long-context rates, from the smallest such size;
    an override without one (a time window, say) may apply to any call, so the base rates
    take the dearer of it and the list price.

    Args:
        entry: One item of ``data`` from ``GET /api/v1/models``.

    Returns:
        The model's prices.

    Raises:
        ValueError: The model's worst case cannot be bounded; the message says why.
    """
    architecture = entry.get("architecture")
    outputs = architecture.get("output_modalities") if isinstance(architecture, Mapping) else None
    if outputs != ["text"]:
        raise ValueError(f"answers with {outputs!r}, not text alone")
    pricing = entry.get("pricing")
    if not isinstance(pricing, Mapping):
        raise ValueError("has no prices")  # noqa: TRY004 - see _decimal
    _refuse_unbounded_fields(pricing)
    listed = {field: value for field, value in pricing.items() if field != "overrides"}
    base = _card(listed)
    long_rates: dict[str, Decimal] | None = None
    above: int | None = None
    for override in _overrides(pricing):
        rates = _card({**listed, **{k: v for k, v in override.items() if k in _TOKEN_FIELDS}})
        threshold = _threshold(override)
        if threshold is None:
            base = _dearest(base, rates)
        else:
            long_rates = rates if long_rates is None else _dearest(long_rates, rates)
            above = threshold if above is None else min(above, threshold)
    if long_rates is None or above is None:
        return _model_price(base, None)
    long_card = _dearest(long_rates, base)
    long_context = LongContextPrice(
        above_input_tokens=above,
        input_per_mtok=long_card["input_per_mtok"],
        output_per_mtok=long_card["output_per_mtok"],
        cache_read_per_mtok=long_card["cache_read_per_mtok"],
        cache_write_per_mtok=long_card["cache_write_per_mtok"],
    )
    return _model_price(base, long_context)


def _model_price(card: dict[str, Decimal], long_context: LongContextPrice | None) -> ModelPrice:
    return ModelPrice(
        input_per_mtok=card["input_per_mtok"],
        output_per_mtok=card["output_per_mtok"],
        cache_read_per_mtok=card["cache_read_per_mtok"],
        cache_write_per_mtok=card["cache_write_per_mtok"],
        long_context=long_context,
    )


async def _read_listing(client: httpx2.AsyncClient, url: str, timeout_s: float) -> list[Any]:
    try:
        reply = await client.get(url, timeout=timeout_s)
    except httpx2.HTTPError as exc:
        raise ModelListUnavailableError(f"OpenRouter's model list could not be read: {exc!r}") from exc
    if reply.status_code != httpx2.codes.OK:
        raise ModelListUnavailableError(f"OpenRouter's model list answered {reply.status_code}")
    try:
        data = reply.json().get("data")
    except (ValueError, AttributeError):
        data = None
    if not isinstance(data, list):
        raise ModelListUnavailableError("OpenRouter's model list is not in the expected shape")
    return data


async def openrouter_models(
    model_ids: Sequence[str],
    *,
    client: httpx2.AsyncClient | None = None,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 10.0,
) -> list[ModelSpec]:
    """Price the named models from OpenRouter's public model list.

    No key is needed for the list. Read it at start-up: the prices are fixed from then on,
    and each call caps what OpenRouter may charge at them.

    Args:
        model_ids: OpenRouter model ids, such as ``"openai/gpt-5.6-mini"``.
        client: An HTTP client to use; a short-lived one is made if omitted.
        base_url: The API root.
        timeout_s: Timeout for reading the list.

    Returns:
        One :class:`ModelSpec` per id, in the order given, for the ``openrouter`` provider.

    Raises:
        ValueError: No ids, or the same id twice.
        ModelListUnavailableError: The list could not be read.
        UnpricedModelError: An id is not listed, or its cost cannot be bounded.
    """
    if not model_ids:
        raise ValueError("name at least one OpenRouter model")
    repeated = sorted({model for model in model_ids if list(model_ids).count(model) > 1})
    if repeated:
        raise ValueError(f"models named more than once: {repeated}")
    url = base_url.rstrip("/") + "/models"
    if client is None:
        async with httpx2.AsyncClient() as owned:
            listing = await _read_listing(owned, url, timeout_s)
    else:
        listing = await _read_listing(client, url, timeout_s)
    by_id = {
        item["id"]: item for item in listing if isinstance(item, Mapping) and isinstance(item.get("id"), str)
    }
    problems: dict[str, str] = {}
    specs: list[ModelSpec] = []
    for model in model_ids:
        entry = by_id.get(model)
        if entry is None:
            problems[model] = "not in OpenRouter's model list"
            continue
        try:
            price = price_from_listing(entry)
        except ValueError as exc:
            problems[model] = str(exc)
            continue
        specs.append(ModelSpec(name=model, provider=PROVIDER_NAME, price=price))
    if problems:
        raise UnpricedModelError(problems)
    return specs


# --------------------------------------------------------------------------- calls


def _short(text: object) -> str:
    value = str(text) if text is not None else ""
    return value if len(value) <= _MAX_MESSAGE_CHARS else value[:_MAX_MESSAGE_CHARS] + "..."


def _error_type(error: Mapping[str, Any]) -> str:
    metadata = error.get("metadata")
    kind = metadata.get("error_type") if isinstance(metadata, Mapping) else None
    return kind if isinstance(kind, str) else ""


def _is_refusal(error: Mapping[str, Any]) -> bool:
    if _error_type(error) in _REFUSAL_ERRORS:
        return True
    metadata = error.get("metadata")
    # A moderation block carries the reasons and the flagged input.
    return isinstance(metadata, Mapping) and "reasons" in metadata and "flagged_input" in metadata


def _json_object(reply: httpx2.Response) -> Mapping[str, Any] | None:
    try:
        data = reply.json()
    except ValueError:
        return None
    return data if isinstance(data, Mapping) else None


def _status_error(reply: httpx2.Response) -> ProviderError:
    """Map a non-200 answer. OpenRouter sends one before any provider ran the request."""
    status = reply.status_code
    body = _json_object(reply)
    raw_error = body.get("error") if body is not None else None
    error: Mapping[str, Any] = raw_error if isinstance(raw_error, Mapping) else {}
    message = f"OpenRouter {status}: {_short(error.get('message') or reply.reason_phrase)}"
    if _is_refusal(error):
        # Moderation runs before any model: a refusal is a gateway error, but nothing was billed.
        return ProviderRefusalError(message, usage=Usage(input_tokens=0, output_tokens=0))
    if status == 429:
        return ProviderRateLimitedError(message)
    if status == 408:
        # A timeout keeps the worst case, as everywhere in the gateway, though the status says
        # the request had not reached a model.
        return ProviderTimeoutError(message)
    # Credentials, credits, permissions, an unknown model, a redirect or a server error:
    # this provider cannot serve the call, so the breaker counts it and the tier falls back.
    if status >= 500 or status in {401, 402, 403, 404} or 300 <= status < 400:
        return ProviderUnavailableError(message)
    return ProviderValidationError(message)


def _generation_error(raw_error: object, usage: Usage | None) -> ProviderError:
    """Map an error reported inside a 200 answer: an upstream provider had the request."""
    error: Mapping[str, Any] = raw_error if isinstance(raw_error, Mapping) else {}
    message = f"OpenRouter generation failed: {_short(error.get('message') or 'no answer')}"
    if _is_refusal(error):
        return ProviderRefusalError(message, usage=usage)
    if _error_type(error) in _REQUEST_ERRORS:
        return ProviderValidationError(message, usage=usage)
    return ProviderConnectionLostError(message, usage=usage)


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage(raw: object) -> Usage | None:
    """Token counts from a chat-completions ``usage``; ``None`` when they cannot be read.

    ``prompt_tokens`` includes the cached reads and the cache writes, which
    ``prompt_tokens_details`` breaks out.
    """
    if not isinstance(raw, Mapping):
        return None
    prompt = _count(raw.get("prompt_tokens"))
    completion = _count(raw.get("completion_tokens"))
    if prompt is None or completion is None:
        return None
    details = raw.get("prompt_tokens_details")
    details = details if isinstance(details, Mapping) else {}
    read = _count(details.get("cached_tokens")) or 0
    write = _count(details.get("cache_write_tokens")) or 0
    if read + write > prompt:
        # Counts that do not add up: price every prompt token as plain input, writes on top.
        return Usage(input_tokens=prompt, output_tokens=completion, cache_write_tokens=write)
    return Usage(
        input_tokens=prompt - read - write,
        output_tokens=completion,
        cache_read_tokens=read,
        cache_write_tokens=write,
    )


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part["text"]
            for part in content
            if isinstance(part, Mapping) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    return ""


def _wire_rate(rate: Decimal) -> float:
    return float(rate)


def _body(request: ProviderRequest, price: ModelPrice) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    if request.system:
        # Content parts in the shape OpenRouter accepts, cache markers included.
        messages.append({"role": "system", "content": [dict(block) for block in request.system]})
    messages.extend({"role": message.role, "content": message.content} for message in request.messages)
    return {
        "model": request.model,
        "messages": messages,
        "max_tokens": request.max_output_tokens,
        "stream": False,
        "provider": {
            "max_price": {
                "prompt": _wire_rate(price.input_per_mtok),
                "completion": _wire_rate(price.output_per_mtok),
            }
        },
    }


class OpenRouterProvider:
    """Calls OpenRouter's chat completions, one model per attempt, capped at that model's prices."""

    def __init__(
        self,
        models: Iterable[ModelSpec],
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        client: httpx2.AsyncClient | None = None,
        app_url: str | None = None,
        app_title: str | None = None,
    ) -> None:
        """Create the provider.

        Args:
            models: The routable models; those whose provider is ``"openrouter"`` give
                the prices each call is capped at.
            api_key: The OpenRouter key; read from ``OPENROUTER_API_KEY`` if omitted.
            base_url: The API root.
            client: An HTTP client to use; one is made (and closed by :meth:`aclose`) if omitted.
            app_url: Sent as ``HTTP-Referer``, for OpenRouter's app attribution.
            app_title: Sent as ``X-OpenRouter-Title``, for OpenRouter's app attribution.

        Raises:
            ValueError: No model names the ``openrouter`` provider.
            RuntimeError: No API key was given or found.
        """
        self._prices = {spec.name: spec.price for spec in models if spec.provider == PROVIDER_NAME}
        if not self._prices:
            raise ValueError(f"no model names the provider {PROVIDER_NAME!r}")
        key = (os.environ.get(API_KEY_ENV, "") if api_key is None else api_key).strip()
        if not key:
            raise RuntimeError(f"set {API_KEY_ENV} or pass api_key= to use OpenRouter")
        self._headers = {"Authorization": f"Bearer {key}"}
        if app_url:
            self._headers["HTTP-Referer"] = app_url
        if app_title:
            self._headers["X-OpenRouter-Title"] = app_title
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._owns_client = client is None
        self._client = httpx2.AsyncClient() if client is None else client

    @property
    def name(self) -> str:
        """Provider name."""
        return PROVIDER_NAME

    async def complete(self, request: ProviderRequest) -> ProviderResponse:
        """Send one chat-completions request.

        Args:
            request: The scrubbed, cache-shaped request.

        Returns:
            Response text and usage.

        Raises:
            ProviderError: A mapped subclass for every failure.
        """
        price = self._prices.get(request.model)
        if price is None:
            raise ProviderValidationError(
                f"{request.model!r} has no price: give OpenRouterProvider its ModelSpec"
            )
        try:
            reply = await self._client.post(
                self._url, json=_body(request, price), headers=self._headers, timeout=request.timeout_s
            )
        except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout, httpx2.ProxyError) as exc:
            # No connection was made, so nothing was sent and nothing billed.
            raise ProviderUnavailableError(f"OpenRouter was not reached: {exc!r}") from exc
        except httpx2.TimeoutException as exc:
            raise ProviderTimeoutError(f"{request.model} exceeded {request.timeout_s}s") from exc
        except httpx2.TransportError as exc:
            raise ProviderConnectionLostError(f"the connection to OpenRouter failed: {exc!r}") from exc
        if reply.status_code != httpx2.codes.OK:
            raise _status_error(reply)
        return self._answer(request, price, reply)

    def _answer(
        self, request: ProviderRequest, price: ModelPrice, reply: httpx2.Response
    ) -> ProviderResponse:
        data = _json_object(reply)
        if data is None:
            raise ProviderConnectionLostError("OpenRouter answered 200 with a body that is not a JSON object")
        usage = _usage(data.get("usage"))
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        raw_error = data.get("error")
        if raw_error is None and isinstance(choice, Mapping):
            raw_error = choice.get("error")
        if raw_error is not None or not isinstance(choice, Mapping) or choice.get("finish_reason") == "error":
            # The status was sent when a provider accepted the request: it may have billed.
            raise _generation_error(raw_error, usage)
        if usage is None:
            raise ProviderConnectionLostError("OpenRouter answered without readable token usage")
        _check_cost(request.model, price, usage, data.get("usage"))
        message = choice.get("message")
        message = message if isinstance(message, Mapping) else {}
        if choice.get("finish_reason") == "content_filter" or message.get("refusal"):
            raise ProviderRefusalError(f"{request.model} declined the request", usage=usage)
        return ProviderResponse(text=_text(message.get("content")), model=request.model, usage=usage)

    async def aclose(self) -> None:
        """Close the HTTP client this provider made (a client passed in is left open)."""
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> Self:
        """Use the provider as an async context manager that closes its client on exit."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the client this provider made."""
        await self.aclose()


def _check_cost(model: str, price: ModelPrice, usage: Usage, raw_usage: object) -> None:
    reported = raw_usage.get("cost") if isinstance(raw_usage, Mapping) else None
    if isinstance(reported, bool) or not isinstance(reported, int | float | str):
        return
    try:
        reported_usd = Decimal(str(reported))
    except InvalidOperation:
        return
    card_usd = cost_usd(price, usage)
    if reported_usd.is_finite() and reported_usd > card_usd:
        logger.warning(
            "openrouter_cost_above_card",
            model=model,
            reported_usd=str(reported_usd),
            card_usd=str(card_usd),
        )
