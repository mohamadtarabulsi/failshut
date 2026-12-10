"""Put the fail-closed gateway in front of your own LLM provider.

Run against the Postgres and Redis in ``AGENTFUSE_DATABASE_URL`` and ``AGENTFUSE_REDIS_URL``::

    agentfuse-migrate
    python examples/gateway_quickstart.py

Replace ``EchoProvider`` with your adapter. Prices are illustrative, not production.
"""

from __future__ import annotations

import asyncio
import sys
from decimal import Decimal

from agentfuse.core import Settings, configure_logging
from agentfuse.llm import (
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

# Placeholder prices per million tokens.
PRICE = ModelPrice(
    input_per_mtok=Decimal("1"),
    output_per_mtok=Decimal("5"),
    cache_read_per_mtok=Decimal("0.1"),
    cache_write_per_mtok=Decimal("1.25"),
)


class EchoProvider:
    """Stand-in for a real provider backend."""

    def __init__(self, name: str, *, down: bool = False) -> None:
        """Create the provider.

        Args:
            name: Provider name.
            down: Fail every call, to show the fallback.
        """
        self._name = name
        self._down = down

    @property
    def name(self) -> str:
        """Provider name."""
        return self._name

    async def complete(self, request: ProviderRequest) -> ProviderResponse:
        """Answer one request: honour ``request.timeout_s``, raise ``ProviderError`` subclasses.

        Args:
            request: The scrubbed request from the gateway.

        Returns:
            The text and token usage.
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
        settings: Process settings (``AGENTFUSE_*``).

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
            # Refusals carry a stable reason code.
            print(f"refused: {exc.reason}")
            raise
        except ProviderError as exc:
            # Another model would not fix this, so no fallback.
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
