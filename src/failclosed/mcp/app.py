"""One call from settings to a guarded MCP ASGI app.

``create_mcp_app`` opens the Postgres pool and the Redis client, builds the token
verifier from settings (a public key file or a JWKS URL), and wires the kill switch, the
audit log, the tenant book and your market data. Serve ``service.app`` with any ASGI
server and call ``await service.aclose()`` on shutdown::

    service = await create_mcp_app(Settings.from_env(), market=MyMarket())
    try:
        await uvicorn.Server(uvicorn.Config(service.app, host="127.0.0.1", port=8765)).serve()
    finally:
        await service.aclose()
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import asyncpg
import redis.asyncio as aioredis

from failclosed.core.clock import SystemClock
from failclosed.core.db import PoolSource, create_pool
from failclosed.core.redis_client import make_redis
from failclosed.core.settings import Settings
from failclosed.mcp.audit import ToolAudit
from failclosed.mcp.auth import TokenVerifier
from failclosed.mcp.config import resource_from_settings, split_list, verifier_from_settings
from failclosed.mcp.guard import GuardMiddleware
from failclosed.mcp.market import MarketData
from failclosed.mcp.repository import TenantRepository
from failclosed.mcp.server import DEFAULT_INSTRUCTIONS, ServerDeps, build_app
from failclosed.mcp.tools import TOOLS, TenantBookSource, ToolDeps, ToolSpec
from failclosed.rails.kill_switch import KillSwitch


@dataclass
class McpService:
    """The ASGI app and the connections it owns."""

    app: GuardMiddleware
    pool: asyncpg.Pool
    redis: aioredis.Redis

    async def aclose(self) -> None:
        """Close the Redis client and the Postgres pool."""
        await _close(self.pool, self.redis)


async def _close(pool: asyncpg.Pool, redis: aioredis.Redis) -> None:
    try:
        await redis.aclose()
    finally:
        await pool.close()


async def create_mcp_app(
    settings: Settings,
    *,
    market: MarketData,
    tools: Sequence[ToolSpec] = TOOLS,
    tenants: TenantBookSource | None = None,
    name: str = "failclosed",
    instructions: str = DEFAULT_INSTRUCTIONS,
) -> McpService:
    """Build the guarded MCP app from settings.

    Args:
        settings: Process settings (``FAILCLOSED_*``).
        market: Your market data.
        tools: Tools to serve; the built-in three by default.
        tenants: Where tenant books come from; Postgres under row-level security by default.
        name: Server name reported to clients.
        instructions: Instructions reported to clients.

    Returns:
        The service; close it on shutdown.

    Raises:
        MissingSettingError: The database or Redis URL is not set.
    """
    settings.require("database_url", "redis_url")
    verifier = await verifier_from_settings(settings)
    # The Redis client first: it connects lazily, so a malformed URL fails here, before a pool is open.
    redis = make_redis(
        settings.redis_url,
        socket_timeout_s=settings.redis_socket_timeout_s,
        connect_timeout_s=settings.redis_connect_timeout_s,
    )
    try:
        pool = await create_pool(
            settings.database_url,
            connect_timeout_s=settings.db_connect_timeout_s,
            statement_timeout_s=settings.db_statement_timeout_s,
        )
    except BaseException:
        await redis.aclose()
        raise
    try:
        app = _wire(
            settings,
            PoolSource(pool, acquire_timeout_s=settings.db_acquire_timeout_s),
            redis,
            verifier=verifier,
            market=market,
            tools=tools,
            tenants=tenants,
            name=name,
            instructions=instructions,
        )
    except BaseException:
        await _close(pool, redis)
        raise
    return McpService(app=app, pool=pool, redis=redis)


def _wire(
    settings: Settings,
    db: PoolSource,
    redis: aioredis.Redis,
    *,
    verifier: TokenVerifier,
    market: MarketData,
    tools: Sequence[ToolSpec],
    tenants: TenantBookSource | None,
    name: str,
    instructions: str,
) -> GuardMiddleware:
    timeout = settings.db_statement_timeout_s
    deps = ServerDeps(
        tools=ToolDeps(
            market=market,
            tenants=tenants or TenantRepository(db, timeout_s=timeout, app_role=settings.db_app_role),
            max_loss_limit_usd=settings.max_loss_limit_usd,
        ),
        kill_switch=KillSwitch.from_settings(settings, db, redis),
        audit=ToolAudit(db, timeout_s=timeout),
        tool_timeout_s=settings.mcp_tool_timeout_s,
        clock=SystemClock(),
    )
    return build_app(
        deps,
        verifier=verifier,
        max_body_bytes=settings.mcp_max_body_bytes,
        host=settings.mcp_host,
        allowed_hosts=split_list(settings.mcp_allowed_hosts),
        tools=tools,
        name=name,
        instructions=instructions,
        resource=resource_from_settings(settings, (spec.scope for spec in tools)),
    )
