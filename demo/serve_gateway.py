"""Serve the LLM gateway over HTTP with scriptable providers: ``python -m demo.serve_gateway``.

``POST /v1/complete`` with ``{"prompt": "...", "max_output_tokens": 200}`` returns the
served model, the cost and the fallback trail; a refusal is a 503 carrying a stable
reason code. ``GET /healthz`` reports liveness. Limits come from settings and are
illustrative, not production.
"""

from __future__ import annotations

import asyncio
import os

import uvicorn
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from demo.llm_stack import DemoGateway, Limits, ask, build_gateway
from failclosed.core.clock import SystemClock
from failclosed.core.db import PoolSource, create_pool
from failclosed.core.logging import configure_logging
from failclosed.core.redis_client import make_redis
from failclosed.core.settings import Settings
from failclosed.llm.errors import GatewayRefusedError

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


def build_app(stack: DemoGateway) -> Starlette:
    """The HTTP app around one gateway.

    Args:
        stack: The gateway.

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
            response = await stack.gateway.complete(
                ask(body.prompt, max_output_tokens=body.max_output_tokens)
            )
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


async def serve(settings: Settings, *, host: str, port: int) -> None:
    """Run the service until interrupted.

    Args:
        settings: Process settings.
        host: Bind address.
        port: Bind port.
    """
    pool = await create_pool(
        settings.database_url,
        connect_timeout_s=settings.db_connect_timeout_s,
        statement_timeout_s=settings.db_statement_timeout_s,
    )
    redis = make_redis(
        settings.redis_url,
        socket_timeout_s=settings.redis_socket_timeout_s,
        connect_timeout_s=settings.redis_connect_timeout_s,
    )
    limits = Limits(
        monthly_cap_usd=settings.global_monthly_cap_usd,
        daily_cap_usd=settings.daily_cap_usd_per_provider,
        breaker_failures=settings.breaker_failure_threshold,
        provider_timeout_s=settings.provider_timeout_s,
    )
    stack = build_gateway(
        PoolSource(pool, acquire_timeout_s=settings.db_acquire_timeout_s),
        redis,
        key_prefix="failclosed",
        clock=SystemClock(),
        limits=limits,
    )

    config = uvicorn.Config(
        build_app(stack), host=host, port=port, log_level="warning", timeout_graceful_shutdown=5
    )
    try:
        await uvicorn.Server(config).serve()
    finally:
        await redis.aclose()
        await pool.close()


def main() -> None:
    """Entry point. Bind address and port come from ``GATEWAY_HOST`` and ``GATEWAY_PORT``."""
    configure_logging()
    host = os.environ.get("GATEWAY_HOST", "127.0.0.1")
    port = int(os.environ.get("GATEWAY_PORT", "8080"))
    asyncio.run(serve(Settings.from_env(), host=host, port=port))


if __name__ == "__main__":
    main()
