"""Serve the locked-down MCP server over synthetic data.

Run::

    python -m demo.keys init DIR
    export FAILSHUT_MCP_PUBLIC_KEY_FILE=DIR/issuer.pub.pem
    python -m demo.serve_mcp

Needs a migrated database and Redis. ``FAILSHUT_MCP_JWKS_URL`` can replace the key file.
"""

from __future__ import annotations

import asyncio

import uvicorn

from demo.synthetic_market import SyntheticMarket
from failshut.core.logging import configure_logging
from failshut.core.settings import Settings
from failshut.mcp.app import create_mcp_app
from failshut.mcp.server import DEFAULT_INSTRUCTIONS


async def serve(settings: Settings) -> None:
    """Run the server until interrupted.

    Args:
        settings: Process settings.

    Raises:
        SystemExit: No signing key source is configured.
    """
    if not (settings.mcp_public_key_file or settings.mcp_jwks_url):
        raise SystemExit("set FAILSHUT_MCP_PUBLIC_KEY_FILE (python -m demo.keys init DIR writes one)")
    service = await create_mcp_app(
        settings,
        market=SyntheticMarket(),
        instructions="Synthetic market data for a demo. " + DEFAULT_INSTRUCTIONS,
    )
    config = uvicorn.Config(
        service.app,
        host=settings.mcp_host,
        port=settings.mcp_port,
        log_level="warning",
        lifespan="on",
        timeout_graceful_shutdown=5,
    )
    try:
        await uvicorn.Server(config).serve()
    finally:
        await service.aclose()


def main() -> None:
    """Entry point."""
    configure_logging()
    asyncio.run(serve(Settings.from_env()))


if __name__ == "__main__":
    main()
