"""Put the fail-closed gateway in front of models served by OpenRouter.

Name the models to try, most preferred first::

    export OPENROUTER_API_KEY=...   # openrouter.ai: Settings, then API Keys
    agentfuse-migrate
    python examples/openrouter_quickstart.py mistralai/mistral-nemo meta-llama/llama-3.1-8b-instruct

Without a key it only prices the models. It also reads ``AGENTFUSE_DATABASE_URL`` and
``AGENTFUSE_REDIS_URL``. One call costs a small fraction of a cent.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Sequence

import httpx2

from agentfuse.core import Settings, configure_logging
from agentfuse.llm import (
    GatewayRefusedError,
    GatewayResponse,
    LLMRequest,
    Message,
    ProviderError,
    create_gateway,
)
from agentfuse.llm.providers.openrouter import (
    API_KEY_ENV,
    ModelListUnavailableError,
    OpenRouterProvider,
    openrouter_models,
)

QUESTION = (
    "In one sentence: why reserve the worst-case cost of an LLM call before making it? "
    "Copy the answer to jane@example.com."
)


async def run(
    settings: Settings, model_ids: Sequence[str], *, client: httpx2.AsyncClient | None = None
) -> GatewayResponse | None:
    """Price the models, then make one call through the gateway if a key is set.

    Args:
        settings: Process settings (``AGENTFUSE_*``).
        model_ids: OpenRouter model ids, in the order the gateway tries them.
        client: HTTP client for OpenRouter; one is made if omitted.

    Returns:
        The gateway's response, or ``None`` without a key.
    """
    models = await openrouter_models(model_ids, client=client)
    for spec in models:
        price = spec.price
        print(f"{spec.name}: ${price.input_per_mtok} in, ${price.output_per_mtok} out per million tokens")
    if not os.environ.get(API_KEY_ENV, "").strip():
        return None
    provider = OpenRouterProvider(models, client=client, app_title="agentfuse example")
    try:
        service = await create_gateway(
            settings, providers=[provider], models=models, tiers={"standard": list(model_ids)}
        )
        try:
            request = LLMRequest(
                tier="standard", messages=(Message(role="user", content=QUESTION),), max_output_tokens=120
            )
            try:
                response = await service.gateway.complete(request)
            except GatewayRefusedError as exc:
                print(f"refused: {exc.reason} (the openrouter_error log lines say why)")
                raise
            except ProviderError as exc:
                print(f"provider failed: {type(exc).__name__}: {exc}")
                raise
        finally:
            await service.aclose()
    finally:
        await provider.aclose()
    print(f"served by {response.model} via {response.provider} for ${response.cost_usd}")
    print(f"attempts: {response.attempts}")
    print(f"PII redactions before OpenRouter saw it: {response.pii_redactions}")
    print(f"text: {response.text}")
    return response


def main() -> None:
    """Entry point."""
    model_ids = sys.argv[1:]
    if not model_ids:
        sys.exit("usage: python examples/openrouter_quickstart.py MODEL_ID [MODEL_ID ...]")
    configure_logging(stream=sys.stderr)
    try:
        response = asyncio.run(run(Settings.from_env(), model_ids))
    except (GatewayRefusedError, ProviderError, ModelListUnavailableError, ValueError) as exc:
        sys.exit(str(exc))
    if response is None:
        sys.exit(f"set {API_KEY_ENV} to an OpenRouter API key to call them")


if __name__ == "__main__":
    main()
