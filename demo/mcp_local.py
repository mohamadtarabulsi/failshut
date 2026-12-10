"""Run the guarded MCP app in-process on a free port, with a runtime keypair."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import httpx2
import redis.asyncio as aioredis
import uvicorn
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from demo.synthetic_market import SyntheticMarket
from failclosed.core.clock import Clock
from failclosed.core.db import ConnectionSource
from failclosed.core.settings import DEFAULT_APP_ROLE
from failclosed.mcp.audit import ToolAudit
from failclosed.mcp.auth import TokenVerifier
from failclosed.mcp.keys import KeyPair, generate_keypair, issue_token
from failclosed.mcp.repository import TenantRepository
from failclosed.mcp.server import ServerDeps, build_app
from failclosed.mcp.tools import BUILTIN_SCOPES, ToolDeps
from failclosed.rails.kill_switch import KillSwitch

ISSUER = "failclosed-demo-issuer"
AUDIENCE = "failclosed-mcp"


@dataclass(frozen=True)
class LocalServer:
    """A running server and what a caller needs to reach it."""

    url: str
    keys: KeyPair
    kill_switch: KillSwitch
    market: SyntheticMarket

    def token(self, tenant: str, scopes: Iterable[str] = BUILTIN_SCOPES) -> str:
        """Mint a short-lived token for ``tenant``.

        Args:
            tenant: Tenant id (becomes ``sub``).
            scopes: Granted scopes.

        Returns:
            A signed JWT.
        """
        return issue_token(
            self.keys, tenant=tenant, scopes=scopes, issuer=ISSUER, audience=AUDIENCE, now=datetime.now(UTC)
        )

    @asynccontextmanager
    async def client(self, tenant: str) -> AsyncIterator[Client]:
        """An MCP client authenticated as ``tenant``.

        Args:
            tenant: Tenant id.

        Yields:
            A connected client.
        """
        headers = {"Authorization": f"Bearer {self.token(tenant)}"}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=10.0) as http,
            Client(streamable_http_client(self.url, http_client=http), mode="legacy") as client,
        ):
            yield client


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def local_server(
    db: ConnectionSource,
    redis: aioredis.Redis,
    *,
    key_prefix: str,
    confirmation_phrase: str,
    clock: Clock,
    app_role: str = DEFAULT_APP_ROLE,
) -> AsyncIterator[LocalServer]:
    """Serve the MCP app on 127.0.0.1 until the block exits.

    Args:
        db: Postgres source.
        redis: Redis client.
        key_prefix: Redis namespace for the kill switch.
        confirmation_phrase: Phrase that clears the kill switch.
        clock: Time source.
        app_role: The role tenant reads run as (``FAILCLOSED_DB_APP_ROLE``).

    Yields:
        The running server.
    """
    keys = generate_keypair()
    market = SyntheticMarket()
    kill_switch = KillSwitch(
        db, redis, confirmation_phrase=confirmation_phrase, timeout_s=5, key_prefix=key_prefix, clock=clock
    )
    deps = ServerDeps(
        tools=ToolDeps(
            market=market,
            tenants=TenantRepository(db, timeout_s=5, app_role=app_role),
            max_loss_limit_usd=Decimal("25000"),
        ),
        kill_switch=kill_switch,
        audit=ToolAudit(db, timeout_s=5),
        tool_timeout_s=5,
        clock=clock,
    )
    verifier = TokenVerifier(keys.public_pem, issuer=ISSUER, audience=AUDIENCE, max_lifetime_s=3600)
    port = _free_port()
    app = build_app(deps, verifier=verifier, max_body_bytes=65_536)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    task = asyncio.create_task(server.serve())
    async with asyncio.timeout(10):
        while not server.started:  # noqa: ASYNC110 - uvicorn exposes a flag, not an event
            await asyncio.sleep(0.01)
    try:
        yield LocalServer(f"http://127.0.0.1:{port}/mcp", keys, kill_switch, market)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)
