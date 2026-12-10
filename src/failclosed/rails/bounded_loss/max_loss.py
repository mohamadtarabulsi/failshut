"""Worst-case loss of a position at expiry, from its payoff, in exact Decimal.

A position is a set of exposures on one underlying, valued at one option expiry. Its
profit at expiry is piecewise linear in the underlying price ``S``, with kinks only at
strikes. So the minimum over ``S >= 0`` is at ``S = 0``, at a strike, or at ``S -> inf``.
If the slope beyond the highest strike is negative (more short calls than shares plus
long calls cover), the loss is unbounded.

Each exposure's entry price is what it costs from now: the limit price for an order leg,
the current mark for an existing holding. Options held net long on another expiry can be
passed as written off: they count as expiring worthless, so their entry cost is lost and
their payoff is ignored. That can only overstate the loss, never understate it.
"""

from __future__ import annotations

from collections import defaultdict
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


def written_off_cost(written_off: Iterable[Exposure]) -> Decimal:
    """What options counted as expiring worthless cost, net of what was received for them.

    Args:
        written_off: Exposures in options the position holds net long (or flat).

    Returns:
        The cost in USD: the loss if they all expire worthless.

    Raises:
        ValueError: A stock, or an option held net short. Writing off a short would hide
            its liability, so it is a programming error, never a judgment.
    """
    net: dict[Instrument, int] = defaultdict(int)
    cost = _ZERO
    for exp in written_off:
        net[exp.instrument] += exp.quantity
        cost += exp.quantity * OPTION_MULTIPLIER * exp.entry_price
    if any(not isinstance(inst, OptionContract) or qty < 0 for inst, qty in net.items()):
        raise ValueError("only options held net long can be written off")
    return cost


def max_loss(exposures: Sequence[Exposure], *, written_off: Sequence[Exposure] = ()) -> Decimal | None:
    """Worst-case loss at expiry.

    Args:
        exposures: The position valued at expiry (one underlying, at most one option expiry).
        written_off: Options held net long on other expiries, counted as expiring worthless.

    Returns:
        The largest possible loss as a non-negative amount, or ``None`` if unbounded.
    """
    if slope_beyond_strikes(exposures) < 0:
        return None
    fixed = written_off_cost(written_off)
    points = {_ZERO}
    points.update(exp.instrument.strike for exp in exposures if isinstance(exp.instrument, OptionContract))
    worst = min(pnl_at(exposures, spot) for spot in points) - fixed
    return max(-worst, _ZERO)
