"""Serve live market data through the MCP server, refusing quotes that are too old.

``quote()`` is not async, so it cannot wait on a network call. A background task
fetches quotes into a cache; ``quote()`` reads the cache and refuses a stale quote.

Run::

    failshut-migrate
    export FAILSHUT_MCP_PUBLIC_KEY_FILE=/path/to/issuer.pub.pem
    python examples/live_market.py

Replace ``fetch_quotes`` with a call to your own feed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import structlog
import uvicorn

from failshut.core import Settings, configure_logging
from failshut.mcp import Quote, ToolRefusalError, UnknownSymbolError, create_mcp_app

logger = structlog.get_logger(__name__)

Fetch = Callable[[frozenset[str]], Awaitable[Mapping[str, Quote]]]
Clock = Callable[[], datetime]

UNIVERSE = frozenset({"ALFA", "BRVO"})


class CachedMarket:
    """``MarketData`` over a cache that a background task keeps fresh."""

    def __init__(
        self,
        symbols: Iterable[str],
        fetch: Fetch,
        *,
        max_age_s: float = 5.0,
        fetch_timeout_s: float = 2.0,
        clock: Clock = lambda: datetime.now(UTC),
    ) -> None:
        """Create an empty cache.

        Args:
            symbols: The closed universe; anything else is unknown.
            fetch: Returns the latest quotes for the symbols asked for.
            max_age_s: Refuse a quote whose ``asof`` is older than this.
            fetch_timeout_s: Give up on a fetch after this long.
            clock: Current time, timezone-aware.
        """
        self._symbols = frozenset(symbols)
        self._fetch = fetch
        self._max_age = timedelta(seconds=max_age_s)
        self._fetch_timeout_s = fetch_timeout_s
        self._clock = clock
        self._quotes: dict[str, Quote] = {}

    def is_known(self, symbol: str) -> bool:
        """Return whether ``symbol`` is in the universe."""
        return symbol in self._symbols

    def quote(self, symbol: str) -> Quote:
        """Return the cached quote, or refuse it if missing or stale.

        Raises:
            UnknownSymbolError: Not in the universe.
            ToolRefusalError: No quote, or one older than ``max_age_s`` (reason ``stale_quote``).
        """
        if symbol not in self._symbols:
            raise UnknownSymbolError(symbol)
        quote = self._quotes.get(symbol)
        if quote is None or self._clock() - quote.asof > self._max_age:
            raise ToolRefusalError("stale_quote", f"no current quote for {symbol}")
        return quote

    async def refresh(self) -> None:
        """Fetch once and keep the quotes that pass the checks.

        A failed fetch changes nothing, so old quotes age out and are refused.
        """
        try:
            async with asyncio.timeout(self._fetch_timeout_s):
                fresh = await self._fetch(self._symbols)
            items = list(fresh.items())
        except Exception as exc:  # noqa: BLE001 - any feed failure leaves the cache to age out
            logger.warning("market.fetch_failed", error=type(exc).__name__)
            return
        for symbol, quote in items:
            try:
                keep = isinstance(quote, Quote) and self._usable(symbol, quote)
            except (TypeError, ArithmeticError):  # a NaN or non-number price, a time with no timezone
                keep = False
            if keep:
                self._quotes[symbol] = quote
            else:
                logger.warning("market.quote_dropped", symbol=str(symbol)[:32])

    def _usable(self, symbol: str, quote: Quote) -> bool:
        # In the universe, labelled right, 0 < bid <= ask, not from the future, newer than the cached one.
        if symbol not in self._symbols or quote.symbol != symbol:
            return False
        if not (Decimal(0) < quote.bid <= quote.ask) or quote.asof > self._clock():
            return False
        cached = self._quotes.get(symbol)
        return cached is None or quote.asof >= cached.asof

    async def run(self, interval_s: float = 1.0) -> None:
        """Refresh every ``interval_s`` seconds until cancelled."""
        while True:
            await self.refresh()
            await asyncio.sleep(interval_s)


async def fetch_quotes(symbols: frozenset[str]) -> Mapping[str, Quote]:
    """Made-up quotes. Replace with a call to your feed."""
    now = datetime.now(UTC)
    last = Decimal("100.00")
    return {
        s: Quote(symbol=s, bid=last - Decimal("0.01"), ask=last + Decimal("0.01"), last=last, asof=now)
        for s in symbols
    }


async def serve(settings: Settings) -> None:
    """Fill the cache, keep it fresh, and serve until interrupted.

    Args:
        settings: Process settings (``FAILSHUT_*``).
    """
    market = CachedMarket(UNIVERSE, fetch_quotes)
    await market.refresh()
    refresher = asyncio.create_task(market.run())
    service = await create_mcp_app(settings, market=market)
    try:
        config = uvicorn.Config(
            service.app, host=settings.mcp_host, port=settings.mcp_port, log_level="warning"
        )
        await uvicorn.Server(config).serve()
    finally:
        refresher.cancel()
        await service.aclose()


def main() -> None:
    """Entry point."""
    configure_logging()
    asyncio.run(serve(Settings.from_env()))


if __name__ == "__main__":
    main()
