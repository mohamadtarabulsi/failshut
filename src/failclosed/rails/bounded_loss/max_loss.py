"""Worst-case loss of a position at expiry, from its payoff, in exact Decimal.

A position is a set of exposures on one underlying with at most one option expiry. Its
profit at expiry is piecewise linear in the underlying price ``S``, with kinks only at
strikes. So the minimum over ``S >= 0`` is at ``S = 0``, at a strike, or at ``S -> inf``.
If the slope beyond the highest strike is negative (more short calls than shares plus
long calls cover), the loss is unbounded.

Each exposure's entry price is what it costs from now: the limit price for an order leg,
the current mark for an existing holding.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from failclosed.rails.bounded_loss.types import OPTION_MULTIPLIER, Instrument, OptionContract, Right

_ZERO = Decimal(0)


@dataclass(frozen=True)
class Exposure:
    """A signed quantity of one instrument at an entry price."""

    instrument: Instrument
    quantity: int
    entry_price: Decimal


def _intrinsic(contract: OptionContract, spot: Decimal) -> Decimal:
    if contract.right is Right.CALL:
        return max(spot - contract.strike, _ZERO)
    return max(contract.strike - spot, _ZERO)


def pnl_at(exposures: Iterable[Exposure], spot: Decimal) -> Decimal:
    """Profit (negative = loss) at expiry with the underlying at ``spot``.

    Args:
        exposures: The position.
        spot: Underlying price at expiry.

    Returns:
        Profit in USD.
    """
    total = _ZERO
    for exp in exposures:
        if isinstance(exp.instrument, OptionContract):
            value = _intrinsic(exp.instrument, spot)
            total += exp.quantity * OPTION_MULTIPLIER * (value - exp.entry_price)
        else:
            total += exp.quantity * (spot - exp.entry_price)
    return total


def slope_beyond_strikes(exposures: Iterable[Exposure]) -> int:
    """Shares-equivalent delta at expiry above every strike.

    Args:
        exposures: The position.

    Returns:
        Stock shares plus 100 per net call contract. Negative means unbounded loss.
    """
    slope = 0
    for exp in exposures:
        if isinstance(exp.instrument, OptionContract):
            if exp.instrument.right is Right.CALL:
                slope += exp.quantity * OPTION_MULTIPLIER
        else:
            slope += exp.quantity
    return slope


def max_loss(exposures: Sequence[Exposure]) -> Decimal | None:
    """Worst-case loss at expiry.

    Args:
        exposures: The position (one underlying, at most one expiry).

    Returns:
        The largest possible loss as a non-negative amount, or ``None`` if unbounded.
    """
    if slope_beyond_strikes(exposures) < 0:
        return None
    points = {_ZERO}
    points.update(exp.instrument.strike for exp in exposures if isinstance(exp.instrument, OptionContract))
    worst = min(pnl_at(exposures, spot) for spot in points)
    return max(-worst, _ZERO)
