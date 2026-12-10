"""Types for the bounded-loss validator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

OPTION_MULTIPLIER = 100
"""Shares per standard equity option contract."""


class Right(StrEnum):
    """Option right."""

    CALL = "C"
    PUT = "P"


class Side(StrEnum):
    """Fill side. The validator judges by this, never by what the caller calls the trade."""

    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True, order=True)
class OptionContract:
    """A listed equity option."""

    root: str
    expiry: date
    right: Right
    strike: Decimal


Instrument = str | OptionContract
"""A stock ticker or an option contract."""


@dataclass(frozen=True)
class OrderLeg:
    """One leg as the caller sent it (symbols still unparsed)."""

    symbol: str
    side: Side
    quantity: int
    limit_price: Decimal


@dataclass(frozen=True)
class Holding:
    """A current position. ``quantity`` is signed: shares for stock, contracts for options."""

    symbol: str
    quantity: int
    mark: Decimal


@dataclass(frozen=True)
class AccountSnapshot:
    """What the tenant holds right now."""

    cash_usd: Decimal
    holdings: tuple[Holding, ...]


class Structure(StrEnum):
    """Structures the validator allows."""

    LONG_STOCK = "long_stock"
    LONG_OPTION = "long_option"
    DEBIT_SPREAD = "debit_spread"
    CREDIT_SPREAD = "credit_spread"
    IRON_CONDOR = "iron_condor"
    BUTTERFLY = "butterfly"
    COVERED_CALL = "covered_call"
    CASH_SECURED_PUT = "cash_secured_put"
    CLOSING = "closing"


class Refusal(StrEnum):
    """Why an order was refused."""

    INVALID_ORDER = "invalid_order"
    MIXED_UNDERLYINGS = "mixed_underlyings"
    MIXED_EXPIRIES = "mixed_expiries"
    SHORT_STOCK = "short_stock"
    NAKED_SHORT_CALL = "naked_short_call"
    SHORT_STRADDLE = "short_straddle"
    SHORT_STRANGLE = "short_strangle"
    NAKED_SHORT_PUT = "naked_short_put"
    MAX_LOSS_OVER_LIMIT = "max_loss_over_limit"
    UNSUPPORTED_STRUCTURE = "unsupported_structure"


@dataclass(frozen=True)
class Verdict:
    """The validator's answer.

    ``max_loss_usd`` is the worst-case loss at expiry of the position the order would
    leave on its underlying (holdings plus fills), in whole cents rounded up. It is
    ``None`` when that loss is unbounded or was not computed (an invalid order, mixed
    expiries). ``label_matches`` reports whether the caller's own label agreed with the
    judgment; it never changes the judgment.
    """

    allowed: bool
    structure: Structure | None
    refusal: Refusal | None
    max_loss_usd: Decimal | None
    detail: str
    label_matches: bool | None = None
