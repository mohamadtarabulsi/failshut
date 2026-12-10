"""Serve the LLM gateway over HTTP with scriptable providers: ``python -m demo.serve_gateway``.

``POST /v1/complete`` with ``{"prompt": "...", "max_output_tokens": 200}`` returns the
served model, the cost and the fallback trail; a refusal is a 503 carrying a stable
reason code. ``GET /healthz`` reports liveness. The bind address comes from
``FAILCLOSED_GATEWAY_HOST`` and ``FAILCLOSED_GATEWAY_PORT``; limits come from settings
and are illustrative, not production. The gateway itself is the library's
``create_gateway``; only the two scripted providers are demo parts.
"""

from __future__ import annotations

import asyncio

import uvicorn
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from demo.llm_stack import MODELS, TIERS, ask, demo_blocks
from failclosed.core.logging import configure_logging
from failclosed.core.settings import Settings
from failclosed.llm.errors import GatewayRefusedError
from failclosed.llm.gateway import Gateway
from failclosed.llm.providers.fake import FakeProvider
from failclosed.llm.stack import create_gateway

MAX_BODY_BYTES = 16_384


class CompleteBody(BaseModel):
    """The only accepted request shape."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt: str = Field(min_length=1, max_length=8_000)
    max_output_tokens: int = Field(default=200, ge=1, le=1_024)


async def _read_capped(request: Request) -> bytes | None:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BODY_BYTES:
            return None
    return bytes(body)


def build_app(gateway: Gateway) -> Starlette:
    """The HTTP app around one gateway.

    Args:
        gateway: The gateway.

    Returns:
        A Starlette app.
    """

    async def complete(request: Request) -> JSONResponse:
        raw = await _read_capped(request)
        if raw is None:
            return JSONResponse({"refused": True, "reason": "body_too_large"}, status_code=413)
        try:
            body = CompleteBody.model_validate_json(raw)
        except ValidationError:
            return JSONResponse({"refused": True, "reason": "invalid_body"}, status_code=400)
        try:
            response = await gateway.complete(ask(body.prompt, max_output_tokens=body.max_output_tokens))
        except GatewayRefusedError as exc:
            return JSONResponse({"refused": True, "reason": exc.reason}, status_code=503)
        payload = {
            "model": response.model,
            "provider": response.provider,
            "text": response.text,
            "cost_usd": str(response.cost_usd),
            "attempts": [list(a) for a in response.attempts],
            "pii_redactions": response.pii_redactions,
        }
        return JSONResponse(payload)

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return Starlette(routes=[Route("/v1/complete", complete, methods=["POST"]), Route("/healthz", healthz)])


async def serve(settings: Settings) -> None:
    """Run the service until interrupted.

    Args:
        settings: Process settings.
    """
    service = await create_gateway(
        settings,
        providers=[FakeProvider("provider-a"), FakeProvider("provider-b")],
        models=MODELS,
        tiers=TIERS,
        static_blocks=demo_blocks(),
    )
    config = uvicorn.Config(
        build_app(service.gateway),
        host=settings.gateway_host,
        port=settings.gateway_port,
        log_level="warning",
        timeout_graceful_shutdown=5,
    )
    try:
        await uvicorn.Server(config).serve()
    finally:
        await service.aclose()


def main() -> None:
    """Entry point: ``python -m demo.serve_gateway``."""
    configure_logging()
    asyncio.run(serve(Settings.from_env()))


if __name__ == "__main__":
    main()
