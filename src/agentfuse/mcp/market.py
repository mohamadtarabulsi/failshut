"""The market-data interface the MCP tools read. The demo supplies a synthetic one."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol


class UnknownSymbolError(LookupError):
    """The symbol is not in the market's closed universe."""


@dataclass(frozen=True)
class Quote:
    """A two-sided quote. Every price is a Decimal."""

    symbol: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    asof: datetime

    @property
    def mid(self) -> Decimal:
        """Midpoint of bid and ask."""
        return (self.bid + self.ask) / 2


class MarketData(Protocol):
    """Read-only market data over a closed universe of symbols."""

    def is_known(self, symbol: str) -> bool:
        """Return whether ``symbol`` (ticker or OSI) is in the universe."""
        ...

    def quote(self, symbol: str) -> Quote:
        """Quote a ticker or OSI option symbol.

        Raises:
            UnknownSymbolError: The symbol is not in the universe.
        """
        ...
