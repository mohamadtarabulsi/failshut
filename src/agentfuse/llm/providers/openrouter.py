"""OpenRouter adapter.

Prices each model from OpenRouter's public lists, refuses models whose cost cannot be
bounded, and caps every call at the model's prices. The key comes from
``OPENROUTER_API_KEY`` or ``api_key=``.
"""

from __future__ import annotations

import functools
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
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
    ProviderRejectedAfterStartError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderValidationError,
)
from agentfuse.llm.pricing import LongContextPrice, ModelPrice
from agentfuse.llm.router import ModelSpec
from agentfuse.llm.types import ProviderRequest, ProviderResponse, Usage

logger = structlog.get_logger(__name__)

PROVIDER_NAME = "openrouter"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
API_KEY_ENV = "OPENROUTER_API_KEY"

_PER_MILLION = Decimal(1_000_000)
_PRICE_STEP = Decimal("0.000001")  # ModelPrice precision
# Slack on each cap so float rounding cannot exclude a host priced exactly at it.
_CAP_SLACK = Decimal("0.000000001")
_MAX_MESSAGE_CHARS = 300
_CHAT_PATH = "/api/v1/chat/completions"

_RATES = ("input_per_mtok", "output_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok")
# Fees that never apply: we send no images or audio and never turn on search.
_UNUSED_FIELDS = frozenset({"image", "audio", "input_audio_cache", "web_search"})
_LOWERING_FIELDS = frozenset({"discount"})  # only lowers the bill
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
_SKIPPED_FIELDS = _TOKEN_FIELDS | _UNUSED_FIELDS | _LOWERING_FIELDS | {"overrides"}
# These models search the web on every call.
_SEARCHING_AUTHORS = frozenset({"perplexity"})

# Error types meaning the request itself was bad.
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

_Card = dict[str, Decimal]
_LongPart = tuple[_Card, int]  # long-context rates, prompt size they start above


class UnpricedModelError(ValueError):
    """Some models are not listed or have no bounded price."""

    def __init__(self, problems: Mapping[str, str]) -> None:
        """Create the error.

        Args:
            problems: Model id -> why it cannot be priced.
        """
        detail = "; ".join(f"{model}: {why}" for model, why in sorted(problems.items()))
        super().__init__(f"cannot price these OpenRouter models: {detail}")
        self.problems = dict(problems)


class ModelListUnavailableError(RuntimeError):
    """OpenRouter's model list could not be read."""


# --------------------------------------------------------------------------- prices


def _decimal(value: object, field: str) -> Decimal:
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
    """Price per million tokens, rounded up; ``None`` if absent."""
    if field not in fields:
        return None
    per_token = _decimal(fields[field], field)
    return (per_token * _PER_MILLION).quantize(_PRICE_STEP, rounding=ROUND_CEILING)


def _card(fields: Mapping[str, Any]) -> _Card:
    """The four ModelPrice rates, each the dearest the fields allow."""
    prompt = _per_mtok(fields, "prompt")
    completion = _per_mtok(fields, "completion")
    if prompt is None or completion is None:
        raise ValueError("has no prompt or completion price")
    reasoning = _per_mtok(fields, "internal_reasoning")
    cache_read = _per_mtok(fields, "input_cache_read")
    cache_write = _per_mtok(fields, "input_cache_write")
    if cache_write is None:
        cache_write = _per_mtok(fields, "input_cache_write_1h")
    if cache_write is None:
        # No cache-write price: price writes as input.
        cache_write = prompt
    elif cache_write < prompt:
        # Below input it is a storage fee charged on top of input.
        cache_write += prompt
    return {
        "input_per_mtok": prompt,
        # Reasoning is billed as output.
        "output_per_mtok": completion if reasoning is None else max(completion, reasoning),
        "cache_read_per_mtok": prompt if cache_read is None else cache_read,
        "cache_write_per_mtok": cache_write,
    }


def _dearest(left: _Card, right: _Card) -> _Card:
    return {rate: max(left[rate], right[rate]) for rate in left}


def _join_long(part: _LongPart | None, rates: _Card, above: int) -> _LongPart:
    """Dearest rates of both, from the smaller threshold."""
    if part is None:
        return rates, above
    return _dearest(part[0], rates), min(part[1], above)


def _refuse_unbounded_fields(pricing: Mapping[str, Any]) -> None:
    for field, value in pricing.items():
        if field in _SKIPPED_FIELDS:
            continue
        # Any other fee must be zero.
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
    """Prompt size the override starts above; ``None`` if it can apply to any call."""
    minimum = override.get("min_prompt_tokens")
    if minimum is None:
        return None
    if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 0:
        raise ValueError(f"has a price override with min_prompt_tokens {minimum!r}")
    return minimum - 1 if minimum > 1 else None


def _model_price(base: _Card, long_part: _LongPart | None) -> ModelPrice:
    long_context = None
    if long_part is not None:
        long_rates = _dearest(long_part[0], base)
        long_context = LongContextPrice(
            above_input_tokens=long_part[1],
            input_per_mtok=long_rates["input_per_mtok"],
            output_per_mtok=long_rates["output_per_mtok"],
            cache_read_per_mtok=long_rates["cache_read_per_mtok"],
            cache_write_per_mtok=long_rates["cache_write_per_mtok"],
        )
    return ModelPrice(
        input_per_mtok=base["input_per_mtok"],
        output_per_mtok=base["output_per_mtok"],
        cache_read_per_mtok=base["cache_read_per_mtok"],
        cache_write_per_mtok=base["cache_write_per_mtok"],
        long_context=long_context,
    )


def _price(pricing: Mapping[str, Any]) -> ModelPrice:
    """Dearest rates a model's or host's prices allow.

    Overrides with a prompt size become long-context rates; others raise the base rates.
    """
    _refuse_unbounded_fields(pricing)
    listed = {field: value for field, value in pricing.items() if field != "overrides"}
    base = _card(listed)
    long_part: _LongPart | None = None
    for override in _overrides(pricing):
        rates = _card({**listed, **{k: v for k, v in override.items() if k in _TOKEN_FIELDS}})
        above = _threshold(override)
        if above is None:
            base = _dearest(base, rates)
        else:
            long_part = _join_long(long_part, rates, above)
    return _model_price(base, long_part)


def _rates_of(price: ModelPrice | LongContextPrice) -> _Card:
    return {rate: getattr(price, rate) for rate in _RATES}


def _dearer(left: ModelPrice, right: ModelPrice) -> ModelPrice:
    """Rates covering both prices."""
    long_part: _LongPart | None = None
    for long in (left.long_context, right.long_context):
        if long is not None:
            long_part = _join_long(long_part, _rates_of(long), long.above_input_tokens)
    return _model_price(_dearest(_rates_of(left), _rates_of(right)), long_part)


def price_from_listing(entry: Mapping[str, Any]) -> ModelPrice:
    """Price one entry of OpenRouter's model list.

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
    paths = entry.get("endpoints")
    if isinstance(paths, list) and _CHAT_PATH not in paths:
        raise ValueError(f"is served on {paths!r}, not on chat completions")
    parameters = entry.get("supported_parameters")
    if not isinstance(parameters, list) or "max_tokens" not in parameters:
        raise ValueError("does not take max_tokens, so its output cannot be capped")
    pricing = entry.get("pricing")
    if not isinstance(pricing, Mapping):
        raise ValueError("has no prices")  # noqa: TRY004
    model_id = entry.get("id")
    author = model_id.lstrip("~").split("/")[0] if isinstance(model_id, str) else ""
    if author in _SEARCHING_AUTHORS and _decimal(pricing.get("web_search", 0), "web_search") != 0:
        raise ValueError("searches the web on every call, for a fee its token prices leave out")
    return _price(pricing)


@dataclass(frozen=True)
class _Host:
    """One host of a model and the prices ``max_price`` checks."""

    name: str
    prompt_per_mtok: Decimal
    completion_per_mtok: Decimal
    request_fee: Decimal
    pricing: Mapping[str, Any]

    def price(self) -> ModelPrice:
        try:
            return _price(self.pricing)
        except ValueError as exc:
            raise ValueError(f"is served by {self.name}, which {exc}") from None


def _exact_per_mtok(pricing: Mapping[str, Any], field: str) -> Decimal:
    if field not in pricing:
        raise ValueError("has no prompt or completion price")
    return _decimal(pricing[field], field) * _PER_MILLION


def _host(item: object) -> _Host:
    if not isinstance(item, Mapping):
        raise ValueError(f"has a host described as {item!r}")  # noqa: TRY004
    raw_name = item.get("provider_name")
    name = raw_name if isinstance(raw_name, str) else "an unnamed host"
    pricing = item.get("pricing")
    if not isinstance(pricing, Mapping):
        raise ValueError(f"is served by {name}, which has no prices")  # noqa: TRY004
    try:
        return _Host(
            name=name,
            prompt_per_mtok=_exact_per_mtok(pricing, "prompt"),
            completion_per_mtok=_exact_per_mtok(pricing, "completion"),
            request_fee=_decimal(pricing.get("request", 0), "request"),
            pricing=pricing,
        )
    except ValueError as exc:
        raise ValueError(f"is served by {name}, which {exc}") from None


def price_with_hosts(price: ModelPrice, hosts: Sequence[object]) -> ModelPrice:
    """Raise a model's rates to the dearest of every host its calls may reach.

    ``max_price`` caps only prompt, completion and per-request prices, so any host under
    the cap may charge its own cache and long-context rates. Repeats until the cap settles.

    Args:
        price: The model's own rates, from :func:`price_from_listing`.
        hosts: The ``endpoints`` of ``GET /api/v1/models/{id}/endpoints``.

    Returns:
        The rates to record and to cap calls at.

    Raises:
        ValueError: No host is listed, or a host a call may reach cannot be priced.
    """
    if not hosts:
        # Aliases and routers list no hosts.
        raise ValueError("has no hosts listed (an alias or a router), so what serves it cannot be priced")
    candidates = [_host(item) for item in hosts]
    capped = price
    while True:
        prompt_cap = capped.input_per_mtok + _CAP_SLACK
        completion_cap = capped.output_per_mtok + _CAP_SLACK
        reachable = [
            host.price()
            for host in candidates
            if host.request_fee == 0
            and host.prompt_per_mtok <= prompt_cap
            and host.completion_per_mtok <= completion_cap
        ]
        widened = functools.reduce(_dearer, reachable, price)
        if (widened.input_per_mtok, widened.output_per_mtok) == (
            capped.input_per_mtok,
            capped.output_per_mtok,
        ):
            return widened
        capped = widened


async def _read_data(client: httpx2.AsyncClient, url: str, what: str, timeout_s: float) -> object:
    try:
        reply = await client.get(url, timeout=timeout_s)
    except httpx2.HTTPError as exc:
        raise ModelListUnavailableError(f"OpenRouter's {what} could not be read: {exc!r}") from exc
    if reply.status_code != httpx2.codes.OK:
        raise ModelListUnavailableError(f"OpenRouter's {what} answered {reply.status_code}")
    body = _json_object(reply)
    return body.get("data") if body is not None else None


async def _hosts(client: httpx2.AsyncClient, root: str, model: str, timeout_s: float) -> list[Any]:
    what = f"list of hosts for {model}"
    data = await _read_data(client, f"{root}/models/{model}/endpoints", what, timeout_s)
    hosts = data.get("endpoints") if isinstance(data, Mapping) else None
    if not isinstance(hosts, list):
        raise ModelListUnavailableError(f"OpenRouter's {what} is not in the expected shape")
    return hosts


async def _price_models(
    client: httpx2.AsyncClient, root: str, model_ids: Sequence[str], timeout_s: float
) -> list[ModelSpec]:
    listing = await _read_data(client, f"{root}/models", "model list", timeout_s)
    if not isinstance(listing, list):
        raise ModelListUnavailableError("OpenRouter's model list is not in the expected shape")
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
            price = price_with_hosts(price, await _hosts(client, root, model, timeout_s))
        except ValueError as exc:
            problems[model] = str(exc)
            continue
        specs.append(ModelSpec(name=model, provider=PROVIDER_NAME, price=price))
    if problems:
        raise UnpricedModelError(problems)
    return specs


async def openrouter_models(
    model_ids: Sequence[str],
    *,
    client: httpx2.AsyncClient | None = None,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 10.0,
) -> list[ModelSpec]:
    """Price the named models from OpenRouter's public lists (no key needed).

    Args:
        model_ids: OpenRouter model ids, such as ``"mistralai/mistral-nemo"``.
        client: An HTTP client to use; a short-lived one is made if omitted.
        base_url: The API root.
        timeout_s: Timeout for reading each list.

    Returns:
        One :class:`ModelSpec` per id, in the order given, for the ``openrouter`` provider.

    Raises:
        ValueError: No ids, or the same id twice.
        ModelListUnavailableError: A list could not be read.
        UnpricedModelError: An id is not listed, or its cost cannot be bounded.
    """
    if not model_ids:
        raise ValueError("name at least one OpenRouter model")
    repeated = sorted({model for model in model_ids if list(model_ids).count(model) > 1})
    if repeated:
        raise ValueError(f"models named more than once: {repeated}")
    root = base_url.rstrip("/")
    if client is None:
        async with httpx2.AsyncClient() as owned:
            return await _price_models(owned, root, model_ids, timeout_s)
    return await _price_models(client, root, model_ids, timeout_s)


# --------------------------------------------------------------------------- calls


def _short(text: object) -> str:
    value = str(text)
    return value if len(value) <= _MAX_MESSAGE_CHARS else value[:_MAX_MESSAGE_CHARS] + "..."


def _metadata(error: Mapping[str, Any]) -> Mapping[str, Any]:
    metadata = error.get("metadata")
    return metadata if isinstance(metadata, Mapping) else {}


def _error_type(error: Mapping[str, Any]) -> str:
    kind = _metadata(error).get("error_type")
    return kind if isinstance(kind, str) else ""


def _blocked_before_any_model(error: Mapping[str, Any]) -> bool:
    """Moderation or a guardrail stopped the request."""
    metadata = _metadata(error)
    return ("reasons" in metadata and "flagged_input" in metadata) or "patterns" in metadata


def _is_refusal(error: Mapping[str, Any]) -> bool:
    return _blocked_before_any_model(error) or _error_type(error) in _REFUSAL_ERRORS


def _json_object(reply: httpx2.Response) -> Mapping[str, Any] | None:
    try:
        data = reply.json()
    except ValueError:
        return None
    return data if isinstance(data, Mapping) else None


def _status_error(reply: httpx2.Response) -> ProviderError:
    """Map a non-200 answer to a gateway error."""
    status = reply.status_code
    body = _json_object(reply)
    raw_error = body.get("error") if body is not None else None
    error: Mapping[str, Any] = raw_error if isinstance(raw_error, Mapping) else {}
    message = f"OpenRouter {status}: {_short(error.get('message') or reply.reason_phrase)}"
    if _blocked_before_any_model(error):
        # Stopped before any model ran: nothing billed.
        return ProviderRefusalError(message, usage=Usage(input_tokens=0, output_tokens=0))
    if _error_type(error) in _REFUSAL_ERRORS:
        # A host refused: billing unknown.
        return ProviderRefusalError(message)
    if status == 429:
        return ProviderRateLimitedError(message)
    if status in {408, 504} or _error_type(error) == "timeout":
        # A host may have started: billing unknown.
        return ProviderTimeoutError(message)
    # Key, credits, unknown model or server error: fall back.
    if status >= 500 or status in {401, 402, 403, 404} or 300 <= status < 400:
        return ProviderUnavailableError(message)
    return ProviderValidationError(message)


def _generation_error(raw_error: object, usage: Usage | None, billed: Decimal | None) -> ProviderError:
    """Map an error inside a 200 answer; a host had the request."""
    error: Mapping[str, Any] = raw_error if isinstance(raw_error, Mapping) else {}
    message = f"OpenRouter generation failed: {_short(error.get('message') or 'no answer')}"
    if _is_refusal(error):
        return ProviderRefusalError(message, usage=usage, billed_usd=billed)
    if _error_type(error) in _REQUEST_ERRORS:
        return ProviderRejectedAfterStartError(message, usage=usage, billed_usd=billed)
    return ProviderConnectionLostError(message, usage=usage, billed_usd=billed)


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage(raw: object) -> Usage | None:
    """Token counts from ``usage``; ``None`` if unreadable. ``prompt_tokens`` includes cache tokens."""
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
        # Counts do not add up: price cache tokens on top.
        return Usage(
            input_tokens=prompt, output_tokens=completion, cache_read_tokens=read, cache_write_tokens=write
        )
    return Usage(
        input_tokens=prompt - read - write,
        output_tokens=completion,
        cache_read_tokens=read,
        cache_write_tokens=write,
    )


def _money(value: object) -> Decimal | None:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _charged(raw: object) -> Decimal | None:
    """What OpenRouter says the call cost, plus the upstream charge on your own key (BYOK)."""
    if not isinstance(raw, Mapping):
        return None
    cost = _money(raw.get("cost"))
    details = raw.get("cost_details")
    if cost is None or raw.get("is_byok") is not True or not isinstance(details, Mapping):
        return cost
    upstream = _money(details.get("upstream_inference_cost"))
    return cost if upstream is None else cost + upstream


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


def _wire_cap(rate: Decimal) -> str:
    """Cap as a decimal string, dollars per million tokens."""
    return format(rate + _CAP_SLACK, "f")


def _body(request: ProviderRequest, price: ModelPrice) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    if request.system:
        messages.append({"role": "system", "content": [dict(block) for block in request.system]})
    messages.extend({"role": message.role, "content": message.content} for message in request.messages)
    return {
        "model": request.model,
        "messages": messages,
        "max_tokens": request.max_output_tokens,
        "stream": False,
        "provider": {
            "max_price": {
                "prompt": _wire_cap(price.input_per_mtok),
                "completion": _wire_cap(price.output_per_mtok),
                "request": "0",
            },
            # Skip hosts that would ignore max_tokens.
            "require_parameters": True,
        },
    }


class OpenRouterProvider:
    """Calls OpenRouter chat completions, capped at each model's prices."""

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
        try:
            return await self._complete(request)
        except ProviderError as exc:
            logger.warning("openrouter_error", model=request.model, error=type(exc).__name__, detail=str(exc))
            raise

    async def _complete(self, request: ProviderRequest) -> ProviderResponse:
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
            # Never connected: nothing billed.
            raise ProviderUnavailableError(f"OpenRouter was not reached: {exc!r}") from exc
        except httpx2.TimeoutException as exc:
            raise ProviderTimeoutError(f"{request.model} exceeded {request.timeout_s}s") from exc
        except httpx2.HTTPError as exc:
            # Request may have been sent: billing unknown.
            raise ProviderConnectionLostError(f"the exchange with OpenRouter failed: {exc!r}") from exc
        if reply.status_code != httpx2.codes.OK:
            raise _status_error(reply)
        return _answer(request, reply)

    async def aclose(self) -> None:
        """Close the HTTP client this provider made."""
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> Self:
        """Return this provider."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the client this provider made."""
        await self.aclose()


def _answer(request: ProviderRequest, reply: httpx2.Response) -> ProviderResponse:
    data = _json_object(reply)
    if data is None:
        raise ProviderConnectionLostError("OpenRouter answered 200 with a body that is not a JSON object")
    usage = _usage(data.get("usage"))
    billed = _charged(data.get("usage"))
    choices = data.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    raw_error = data.get("error")
    if raw_error is None and isinstance(choice, Mapping):
        raw_error = choice.get("error")
    if raw_error is not None or not isinstance(choice, Mapping) or choice.get("finish_reason") == "error":
        # A host accepted the request: billing unknown.
        raise _generation_error(raw_error, usage, billed)
    if usage is None:
        raise ProviderConnectionLostError("OpenRouter answered without readable token usage")
    message = choice.get("message")
    message = message if isinstance(message, Mapping) else {}
    if choice.get("finish_reason") == "content_filter" or message.get("refusal"):
        raise ProviderRefusalError(f"{request.model} declined the request", usage=usage, billed_usd=billed)
    if choice.get("finish_reason") == "length":
        logger.warning(
            "openrouter_output_ceiling_reached", model=request.model, output_tokens=usage.output_tokens
        )
    return ProviderResponse(
        text=_text(message.get("content")), model=request.model, usage=usage, billed_usd=billed
    )
