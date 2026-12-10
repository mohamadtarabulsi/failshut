"""Bounded-loss validator: refuse any order whose resulting position can lose without limit."""

from failclosed.rails.bounded_loss.occ import SymbolError, format_osi, parse_instrument, parse_osi
from failclosed.rails.bounded_loss.types import (
    AccountSnapshot,
    Holding,
    OptionContract,
    OrderLeg,
    Refusal,
    Right,
    Side,
    Structure,
    Verdict,
)
from failclosed.rails.bounded_loss.validator import LABELS, check_order

__all__ = [
    "LABELS",
    "AccountSnapshot",
    "Holding",
    "OptionContract",
    "OrderLeg",
    "Refusal",
    "Right",
    "Side",
    "Structure",
    "SymbolError",
    "Verdict",
    "check_order",
    "format_osi",
    "parse_instrument",
    "parse_osi",
]
