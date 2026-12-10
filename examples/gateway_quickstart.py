"""Put the fail-closed gateway in front of your own LLM provider.

Apply the schema once, then run against your own Postgres and Redis::

    failclosed-migrate
    python examples/gateway_quickstart.py

Both read ``FAILCLOSED_DATABASE_URL`` and ``FAILCLOSED_REDIS_URL``. Replace ``EchoProvider``
with your adapter: anything with a ``name`` and an async ``complete`` works, such as
``failclosed.llm.providers.anthropic.AnthropicProvider`` (the ``anthropic`` extra).
Prices and limits here are placeholders: illustrative, not production.
"""

from __future__ import annotations

import asyncio
import sys
from decimal import Decimal

from failclosed.core import Settings, configure_logging
from failclosed.llm import (
    GatewayRefusedError,
    GatewayResponse,
    LLMRequest,
    Message,
    ModelPrice,
    ModelSpec,
    ProviderError,
    ProviderRequest,
    ProviderResponse,
    ProviderUnavailableError,
    Usage,
    create_gateway,
)

# Placeholder prices per million tokens: copy yours from your provider's price list.
PRICE = ModelPrice(
    input_per_mtok=Decimal("1"),
    output_per_mtok=Decimal("5"),
    cache_read_per_mtok=Decimal("0.1"),
    cache_write_per_mtok=Decimal("1.25"),
)


class EchoProvider:
    """Stands in for a real backend. A real adapter calls its API here."""

    def __init__(self, name: str, *, down: bool = False) -> None:
        """Create the provider.

        Args:
            name: Provider name (daily caps and the ledger are kept per provider).
            down: Fail every call, to show the fallback.
        """
        self._name = name
        self._down = down

    @property
    def name(self) -> str:
        """Provider name."""
        return self._name

    async def complete(self, request: ProviderRequest) -> ProviderResponse:
        """Answer one request: honour ``request.timeout_s`` and raise ``ProviderError`` subclasses.

        Args:
            request: What the gateway sends after scrubbing and cache shaping.

        Returns:
            The text and the token usage the provider reports.
        """
        if self._down:
            raise ProviderUnavailableError("backend returned 503")
        text = "You said: " + request.messages[-1].content
        return ProviderResponse(
            model=request.model, text=text, usage=Usage(input_tokens=40, output_tokens=len(text.split()))
        )


async def run(settings: Settings) -> GatewayResponse:
    """Wire the gateway from settings, make one call and show what happened.

    Args:
        settings: Process settings (``FAILCLOSED_*``).

    Returns:
        The gateway's response.
    """
    service = await create_gateway(
        settings,
        providers=[EchoProvider("primary-backend", down=True), EchoProvider("backup-backend")],
        models=[
            ModelSpec(name="main-model", provider="primary-backend", price=PRICE),
            ModelSpec(name="backup-model", provider="backup-backend", price=PRICE),
        ],
        tiers={"standard": ["main-model", "backup-model"]},
    )
    try:
        request = LLMRequest(
            tier="standard",
            messages=(Message(role="user", content="Ring me on +44 20 7946 0123 about the report."),),
            max_output_tokens=100,
        )
        try:
            response = await service.gateway.complete(request)
        except GatewayRefusedError as exc:
            # Every refusal carries a stable reason code (no_model_available lists the models tried).
            print(f"refused: {exc.reason}")
            raise
        except ProviderError as exc:
            # A failure another model would not fix (a refusal, a malformed request): no
            # fallback. The ledger already holds what the provider may have billed for it.
            print(f"provider failed: {type(exc).__name__}: {exc}")
            raise
        print(f"served by {response.model} via {response.provider} for ${response.cost_usd}")
        print(f"attempts: {response.attempts}")
        print(f"PII redactions before the provider saw it: {response.pii_redactions}")
        print(f"text: {response.text}")
        return response
    finally:
        await service.aclose()


def main() -> None:
    """Entry point."""
    configure_logging(stream=sys.stderr)
    asyncio.run(run(Settings.from_env()))


if __name__ == "__main__":
    main()
