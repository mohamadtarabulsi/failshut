"""The demo HTTP front of the gateway: capped body, closed request shape, refusals as 503."""

from __future__ import annotations

from decimal import Decimal

import httpx
import redis.asyncio as aioredis

from demo.llm_stack import build_gateway, with_cap
from demo.serve_gateway import MAX_BODY_BYTES, build_app
from failclosed.core.clock import ManualClock
from failclosed.core.db import SingleConnectionSource
from failclosed.llm.errors import ProviderUnavailableError


async def test_gateway_service_serves_falls_back_and_refuses(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str, clock: ManualClock
) -> None:
    stack = build_gateway(db, redis, key_prefix=key_prefix, clock=clock, limits=with_cap(Decimal(0)))
    transport = httpx.ASGITransport(app=build_app(stack.gateway))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost", timeout=5) as http:
        assert (await http.get("/healthz")).json() == {"status": "ok"}
        assert (await http.post("/v1/complete", content=b"x" * (MAX_BODY_BYTES + 1))).status_code == 413
        assert (await http.post("/v1/complete", json={"prompt": "hi", "model": "x"})).status_code == 400

        stack.provider_a.set_outage("model-large", ProviderUnavailableError("503"))
        # A zero cap is checked after each recorded spend: one call is served, the next refused.
        served = await http.post("/v1/complete", json={"prompt": "Summarise the passage."})
        assert served.status_code == 200
        assert served.json()["attempts"] == [
            ["model-large", "ProviderUnavailableError"],
            ["model-small", "ok"],
        ]

        refused = await http.post("/v1/complete", json={"prompt": "Summarise the passage."})
        assert refused.status_code == 503
        assert refused.json() == {"refused": True, "reason": "spend_cap_engaged"}
