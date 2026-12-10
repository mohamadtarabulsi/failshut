"""Parse OCC/OSI option symbols and plain stock tickers.

OSI form: root (1-6 characters, space-padded to six in the 21-character form), expiry
``YYMMDD``, ``C`` or ``P``, and the strike times 1000 as eight digits. Both the padded
form (``ALFA  260116C00105000``) and the compact form (``ALFA260116C00105000``) parse.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from failclosed.rails.bounded_loss.types import Instrument, OptionContract, Right

_ROOT = r"[A-Z][A-Z0-9.]{0,5}"
# Matched with fullmatch, never match: "$" also matches before a final newline, which would
# read "ALFA\n" as a ticker of its own and judge it apart from the ALFA position.
_OSI_RE = re.compile(rf"(?P<root>{_ROOT})(?P<pad> *)(?P<ymd>\d{{6}})(?P<right>[CP])(?P<strike>\d{{8}})")
_TICKER_RE = re.compile(_ROOT)
_OSI_PADDED_LEN = 21


class SymbolError(ValueError):
    """The symbol is neither a ticker nor a valid OSI option symbol."""


def parse_osi(symbol: str) -> OptionContract:
    """Parse an OSI option symbol.

    Args:
        symbol: Padded or compact OSI symbol.

    Returns:
        The contract.

    Raises:
        SymbolError: Malformed symbol, impossible date or zero strike.
    """
    match = _OSI_RE.fullmatch(symbol)
    if match is None:
        raise SymbolError(f"not an OSI option symbol: {symbol!r}")
    if match["pad"] and len(symbol) != _OSI_PADDED_LEN:
        raise SymbolError(f"padded OSI symbols are exactly 21 characters: {symbol!r}")
    ymd = match["ymd"]
    try:
        expiry = date(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:]))
    except ValueError as exc:
        raise SymbolError(f"impossible expiry in {symbol!r}") from exc
    strike = Decimal(match["strike"]).scaleb(-3)
    if strike <= 0:
        raise SymbolError(f"strike must be positive in {symbol!r}")
    return OptionContract(root=match["root"], expiry=expiry, right=Right(match["right"]), strike=strike)


def format_osi(contract: OptionContract) -> str:
    """Render the padded 21-character OSI symbol.

    Args:
        contract: The contract.

    Returns:
        The OSI symbol.
    """
    strike = int(contract.strike.scaleb(3))
    return f"{contract.root:<6}{contract.expiry:%y%m%d}{contract.right.value}{strike:08d}"


def parse_instrument(symbol: str) -> Instrument:
    """Parse a stock ticker or an OSI option symbol.

    Args:
        symbol: The symbol.

    Returns:
        The ticker string or the option contract.

    Raises:
        SymbolError: Neither form matches.
    """
    if _TICKER_RE.fullmatch(symbol):
        return symbol
    return parse_osi(symbol)


def underlying_of(instrument: Instrument) -> str:
    """Return the underlying ticker of an instrument.

    Args:
        instrument: Ticker or contract.

    Returns:
        The underlying ticker.
    """
    return instrument.root if isinstance(instrument, OptionContract) else instrument
