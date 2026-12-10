"""Serve your own market data and an extra tool through the locked-down MCP server.

Apply the schema once, point the server at your identity provider, then run::

    failclosed-migrate
    export FAILCLOSED_MCP_JWKS_URL=https://auth.example.com/.well-known/jwks.json
    export FAILCLOSED_MCP_ISSUER=https://auth.example.com/
    export FAILCLOSED_MCP_AUDIENCE=https://mcp.example.com/mcp
    python examples/mcp_server.py

(``FAILCLOSED_MCP_PUBLIC_KEY_FILE`` with a PEM public key works instead of a JWKS URL.)
Every call is authenticated, scoped to the token's tenant, audited, and refused while
the kill switch is engaged; your tool inherits all of it. Prices are made up.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import uvicorn
from pydantic import BaseModel, ConfigDict, Field

from failclosed.core import Settings, configure_logging
from failclosed.mcp import (
    DEFAULT_INSTRUCTIONS,
    TOOLS,
    McpService,
    Quote,
    ToolDeps,
    ToolOutput,
    ToolSpec,
    UnknownSymbolError,
    create_mcp_app,
    current_tenant,
    money_text,
)

LAST = {"ALFA": Decimal("101.20"), "BRVO": Decimal("44.85")}  # made-up prices


class MyMarket:
    """Your market data: a closed universe of symbols, each quote in Decimal."""

    def is_known(self, symbol: str) -> bool:
        """Return whether ``symbol`` is in the universe.

        Args:
            symbol: Ticker.

        Returns:
            Whether it is known.
        """
        return symbol in LAST

    def quote(self, symbol: str) -> Quote:
        """Quote one symbol.

        Args:
            symbol: Ticker.

        Returns:
            The quote.

        Raises:
            UnknownSymbolError: Not in the universe.
        """
        if symbol not in LAST:
            raise UnknownSymbolError(symbol)
        last = LAST[symbol]
        return Quote(
            symbol=symbol,
            bid=last - Decimal("0.01"),
            ask=last + Decimal("0.01"),
            last=last,
            asof=datetime.now(UTC),
        )


class SpreadParams(BaseModel):
    """Closed-set arguments: extra fields are refused, and no tenant is accepted."""

    model_config = ConfigDict(extra="forbid", strict=True)

    symbol: str = Field(pattern=r"^[A-Z]{1,5}$")


async def quoted_spread(args: BaseModel, deps: ToolDeps) -> ToolOutput:
    """Report a symbol's bid-ask spread for the calling tenant.

    Args:
        args: Validated ``SpreadParams``.
        deps: Shared dependencies (market data, tenant books).

    Returns:
        The payload, and a short note for the audit row.
    """
    if not isinstance(args, SpreadParams):  # the server validated with ``params``
        raise TypeError(type(args).__name__)
    if not deps.market.is_known(args.symbol):
        return ToolOutput({"refused": True, "reason": "unknown_symbol"}, note="unknown_symbol")
    quote = deps.market.quote(args.symbol)
    payload: dict[str, object] = {
        "tenant": current_tenant(),
        "symbol": quote.symbol,
        "spread": money_text(quote.ask - quote.bid),
    }
    return ToolOutput(payload, note=quote.symbol)


SPREAD = ToolSpec(
    name="quoted_spread",
    description="Bid-ask spread for one symbol in the served universe.",
    scope="spreads:read",
    params=SpreadParams,
    handler=quoted_spread,
)


async def build(settings: Settings) -> McpService:
    """The built-in tools plus ``quoted_spread``, over your market data.

    Args:
        settings: Process settings (``FAILCLOSED_*``).

    Returns:
        The service; close it on shutdown.
    """
    return await create_mcp_app(
        settings,
        market=MyMarket(),
        tools=[*TOOLS, SPREAD],
        name="my-mcp",
        instructions="Quotes for a two-symbol universe. " + DEFAULT_INSTRUCTIONS,
    )


async def serve(settings: Settings) -> None:
    """Serve until interrupted.

    Args:
        settings: Process settings.
    """
    service = await build(settings)
    try:
        config = uvicorn.Config(
            service.app, host=settings.mcp_host, port=settings.mcp_port, log_level="warning"
        )
        await uvicorn.Server(config).serve()
    finally:
        await service.aclose()


def main() -> None:
    """Entry point."""
    configure_logging()
    asyncio.run(serve(Settings.from_env()))


if __name__ == "__main__":
    main()
