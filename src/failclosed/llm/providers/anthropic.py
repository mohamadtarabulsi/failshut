"""Thin Anthropic Messages API adapter, enabled by ``FAILCLOSED_ANTHROPIC_ENABLED=1``.

Requires the optional ``anthropic`` extra (see the README's install section). The SDK reads its
credentials from the environment (``ANTHROPIC_API_KEY`` or an ``ant auth login``
profile); nothing here stores a key.

Choices that keep the gateway's accounting honest:

* ``max_retries=0``: the gateway owns retries and fallback, so one gateway attempt is
  exactly one billable request.
* An explicit per-request timeout from :class:`ProviderRequest`.
* No server-side model fallback: the ledger prices the model it asked for, and the
  daily-cap reservation is sized for that model's prices.
* ``stop_reason == "refusal"`` maps to :class:`ProviderRefusalError`, which the breaker
  ignores (a refusal says nothing about provider health). It carries the usage the
  response reported, so a billed refusal is recorded at its exact cost.
* A connection error is "unavailable, not billed" only when the connection was never
  made; once the request may have been sent, it may have billed.
"""

from __future__ import annotations

import os
from typing import Any

from failclosed.llm.errors import (
    ProviderConnectionLostError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRefusalError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderValidationError,
)
from failclosed.llm.types import ProviderRequest, ProviderResponse, Usage

ENABLE_ENV = "FAILCLOSED_ANTHROPIC_ENABLED"


def anthropic_enabled(environ: dict[str, str] | None = None) -> bool:
    """Return whether the real provider is switched on.

    Args:
        environ: Environment to read; defaults to ``os.environ``.

    Returns:
        ``True`` when ``FAILCLOSED_ANTHROPIC_ENABLED`` is a truthy value.
    """
    env = os.environ if environ is None else environ
    return env.get(ENABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


class AnthropicProvider:
    """Calls the Anthropic Messages API through the official SDK."""

    def __init__(self, *, client: Any | None = None) -> None:  # noqa: ANN401 - SDK client is optional
        """Create the provider.

        Args:
            client: An ``anthropic.AsyncAnthropic`` instance; built from the environment if omitted.

        Raises:
            RuntimeError: If the provider is not enabled or the SDK is not installed.
        """
        if client is None:
            if not anthropic_enabled():
                raise RuntimeError(f"set {ENABLE_ENV}=1 to use the Anthropic provider")
            import anthropic  # noqa: PLC0415 - optional dependency

            client = anthropic.AsyncAnthropic(max_retries=0)
        self._client = client

    @property
    def name(self) -> str:
        """Provider name."""
        return "anthropic"

    async def complete(self, request: ProviderRequest) -> ProviderResponse:
        """Send one Messages API request.

        Args:
            request: The scrubbed, cache-shaped request.

        Returns:
            Response text and usage.

        Raises:
            ProviderError: A mapped subclass for every SDK failure.
        """
        import anthropic  # noqa: PLC0415 - optional dependency

        system: Any = [dict(block) for block in request.system]
        messages: Any = [{"role": m.role, "content": m.content} for m in request.messages]
        try:
            message = await self._client.with_options(timeout=request.timeout_s).messages.create(
                model=request.model,
                max_tokens=request.max_output_tokens,
                system=system,
                messages=messages,
            )
        except anthropic.APITimeoutError as exc:
            raise ProviderTimeoutError(str(exc)) from exc
        except anthropic.RateLimitError as exc:
            raise ProviderRateLimitedError(str(exc)) from exc
        except (anthropic.BadRequestError, anthropic.UnprocessableEntityError) as exc:
            raise ProviderValidationError(str(exc)) from exc
        except anthropic.APIStatusError as exc:
            raise _map_status(exc.status_code, str(exc)) from exc
        except anthropic.APIConnectionError as exc:
            if _never_connected(exc):
                raise ProviderUnavailableError(str(exc)) from exc
            raise ProviderConnectionLostError(str(exc)) from exc
        usage = Usage(
            input_tokens=message.usage.input_tokens,
            output_tokens=message.usage.output_tokens,
            cache_read_tokens=message.usage.cache_read_input_tokens or 0,
            cache_write_tokens=message.usage.cache_creation_input_tokens or 0,
        )
        if message.stop_reason == "refusal":
            raise ProviderRefusalError(f"{request.model} declined the request", usage=usage)
        text = "".join(
            block.text for block in message.content if isinstance(block, anthropic.types.TextBlock)
        )
        return ProviderResponse(text=text, model=request.model, usage=usage)


def _never_connected(exc: BaseException) -> bool:
    """Whether the request certainly never reached the provider (no connection was made)."""
    import httpx2  # noqa: PLC0415 - installed with the optional anthropic extra

    cause = exc.__cause__
    while cause is not None:
        if isinstance(cause, (httpx2.ConnectError, httpx2.ProxyError)):
            return True
        cause = cause.__cause__
    return False


def _map_status(status: int, detail: str) -> ProviderError:
    # Auth, permission and not-found errors mean "this provider cannot serve us": they
    # count toward the breaker so the tier falls back. Other 4xx are the caller's fault.
    if status >= 500 or status in {401, 403, 404}:
        return ProviderUnavailableError(detail)
    return ProviderValidationError(detail)
