"""Serve the locked-down MCP server over synthetic data: ``python -m demo.serve_mcp``.

Needs ``FAILCLOSED_MCP_PUBLIC_KEY_FILE`` (``python -m demo.keys init DIR`` writes one),
a migrated database and Redis. Every limit comes from settings and is illustrative.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import uvicorn

from demo.synthetic_market import SyntheticMarket
from failclosed.core.clock import SystemClock
from failclosed.core.db import PoolSource, create_pool
from failclosed.core.logging import configure_logging
from failclosed.core.redis_client import make_redis
from failclosed.core.settings import Settings
from failclosed.mcp.audit import ToolAudit
from failclosed.mcp.auth import TokenVerifier
from failclosed.mcp.repository import TenantRepository
from failclosed.mcp.server import ServerDeps, build_app
from failclosed.mcp.tools import ToolDeps
from failclosed.rails.kill_switch import KillSwitch


async def serve(settings: Settings) -> None:
    """Run the server until interrupted.

    Args:
        settings: Process settings.

    Raises:
        SystemExit: No public key file is configured.
    """
    if not settings.mcp_public_key_file:
        raise SystemExit("set FAILCLOSED_MCP_PUBLIC_KEY_FILE (python -m demo.keys init DIR writes one)")
    public_pem = await asyncio.to_thread(Path(settings.mcp_public_key_file).read_bytes)
    verifier = TokenVerifier(
        public_pem,
        issuer=settings.mcp_issuer,
        audience=settings.mcp_audience,
        max_lifetime_s=settings.mcp_token_max_lifetime_s,
    )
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
    db = PoolSource(pool, acquire_timeout_s=settings.db_acquire_timeout_s)
    timeout = settings.db_statement_timeout_s
    deps = ServerDeps(
        tools=ToolDeps(
            market=SyntheticMarket(),
            tenants=TenantRepository(db, timeout_s=timeout),
            max_loss_limit_usd=settings.max_loss_limit_usd,
        ),
        kill_switch=KillSwitch(
            db, redis, confirmation_phrase=settings.kill_switch_confirmation, timeout_s=timeout
        ),
        audit=ToolAudit(db, timeout_s=timeout),
        tool_timeout_s=settings.mcp_tool_timeout_s,
        clock=SystemClock(),
    )
    app = build_app(
        deps,
        verifier=verifier,
        max_body_bytes=settings.mcp_max_body_bytes,
        host=settings.mcp_host,
        allowed_hosts=[h.strip() for h in settings.mcp_allowed_hosts.split(",") if h.strip()],
    )
    config = uvicorn.Config(
        app,
        host=settings.mcp_host,
        port=settings.mcp_port,
        log_level="warning",
        lifespan="on",
        timeout_graceful_shutdown=5,
    )
    try:
        await uvicorn.Server(config).serve()
    finally:
        await redis.aclose()
        await pool.close()


def main() -> None:
    """Entry point."""
    configure_logging()
    asyncio.run(serve(Settings.from_env()))


if __name__ == "__main__":
    main()
