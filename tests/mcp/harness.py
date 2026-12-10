"""Runs the guarded MCP app under uvicorn on a free port, backed by the test DB and Redis."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import asyncpg
import httpx2
import redis.asyncio as aioredis
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from demo.synthetic_market import SyntheticMarket
from failclosed.core.clock import ManualClock
from failclosed.core.db import ConnectionSource
from failclosed.mcp.audit import ToolAudit
from failclosed.mcp.auth import TokenVerifier
from failclosed.mcp.guard import ProtectedResource
from failclosed.mcp.keys import KeyPair, generate_keypair, issue_token
from failclosed.mcp.repository import APP_ROLE, TenantRepository
from failclosed.mcp.server import ServerDeps, build_app
from failclosed.mcp.tools import BUILTIN_SCOPES, TOOLS, ToolDeps, ToolSpec
from failclosed.rails.kill_switch import KillSwitch

ISSUER = "failclosed-test-issuer"
AUDIENCE = "failclosed-mcp"
PHRASE = "resume: cause understood and fixed"
BODY_CAP = 16_384
TENANT_A = "ACCT-DEMO-0001"
TENANT_B = "ACCT-DEMO-0002"


@dataclass
class Harness:
    url: str
    keys: KeyPair
    kill_switch: KillSwitch
    market: SyntheticMarket

    def token(self, tenant: str = TENANT_A, scopes: Iterable[str] = BUILTIN_SCOPES, **kwargs: object) -> str:
        return issue_token(
            self.keys,
            tenant=tenant,
            scopes=scopes,
            issuer=kwargs.pop("issuer", ISSUER),  # type: ignore[arg-type]
            audience=kwargs.pop("audience", AUDIENCE),  # type: ignore[arg-type]
            now=kwargs.pop("now", datetime.now(UTC)),  # type: ignore[arg-type]
            **kwargs,  # type: ignore[arg-type]
        )

    @asynccontextmanager
    async def client(self, token: str | None = None) -> AsyncIterator[Client]:
        headers = {"Authorization": f"Bearer {token or self.token()}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=10.0) as http,
            Client(streamable_http_client(self.url, http_client=http), mode="legacy") as client,
        ):
            yield client


async def seed_tenants(conn: asyncpg.Connection, market: SyntheticMarket) -> None:
    """Two tenants. A holds 100 ALFA; B holds 50 BRVO (too few to cover a call) and one long BRVO call."""
    call = held_call(market)
    await conn.executemany(
        "INSERT INTO tenant_accounts (tenant_id, cash_usd) VALUES ($1, $2)",
        [(TENANT_A, Decimal("50000")), (TENANT_B, Decimal("1000"))],
    )
    await conn.executemany(
        "INSERT INTO tenant_positions (tenant_id, symbol, quantity) VALUES ($1, $2, $3)",
        [(TENANT_A, "ALFA", 100), (TENANT_B, "BRVO", 50), (TENANT_B, call, 1)],
    )


def held_call(market: SyntheticMarket) -> str:
    """The lowest-strike BRVO call at the nearest expiry: tenant B owns one."""
    return next(s for s in market.chain("BRVO", market.expiries()[0]) if s[12] == "C")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def running_server(
    db: ConnectionSource,
    redis: aioredis.Redis,
    key_prefix: str,
    *,
    audit_db: ConnectionSource | None = None,
    tools: Sequence[ToolSpec] = TOOLS,
    resource: ProtectedResource | None = None,
    verifier: TokenVerifier | None = None,
    keys: KeyPair | None = None,
    app_role: str = APP_ROLE,
) -> AsyncIterator[Harness]:
    keys = keys or generate_keypair()
    market = SyntheticMarket()
    kill_switch = KillSwitch(db, redis, confirmation_phrase=PHRASE, timeout_s=5, key_prefix=key_prefix)
    deps = ServerDeps(
        tools=ToolDeps(
            market=market,
            tenants=TenantRepository(db, timeout_s=5, app_role=app_role),
            max_loss_limit_usd=Decimal("25000"),
        ),
        kill_switch=kill_switch,
        audit=ToolAudit(audit_db or db, timeout_s=5),
        tool_timeout_s=5,
        clock=ManualClock(),
    )
    verifier = verifier or TokenVerifier(
        keys.public_pem, issuer=ISSUER, audience=AUDIENCE, max_lifetime_s=3600
    )
    app = build_app(deps, verifier=verifier, max_body_bytes=BODY_CAP, tools=tools, resource=resource)
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    )
    task = asyncio.create_task(server.serve())
    async with asyncio.timeout(10):
        while not server.started:  # noqa: ASYNC110 - uvicorn exposes a flag, not an event
            await asyncio.sleep(0.01)
    try:
        yield Harness(url=f"http://127.0.0.1:{port}/mcp", keys=keys, kill_switch=kill_switch, market=market)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)


def expired(harness: Harness) -> str:
    return harness.token(now=datetime.now(UTC) - timedelta(hours=2))
