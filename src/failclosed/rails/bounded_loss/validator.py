"""Bounded-loss validator: allow an order only if the resulting position's loss is bounded.

The order is judged by what its fills would do to the tenant's CURRENT position, never
by what the caller calls it. A "covered call" with no shares behind it is a naked short
call; a "close" with nothing to close opens a short.

Steps:

1. Parse and sanity-check every leg (OSI parser for options); one underlying only.
2. All-buy orders can lose at most what they pay. Otherwise build the resulting position
   (current holdings plus the order's fills) and refuse short stock, unbounded payoffs
   (naked calls, short straddles and strangles), and short puts without cash behind them.
3. Refuse if the worst-case loss exceeds the tenant's limit (illustrative, not production).
4. Name the structure. Anything not on the allow-list is refused: unknown shapes fail closed.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from failclosed.core.decimal_money import MoneyError, to_money
from failclosed.rails.bounded_loss.max_loss import Exposure, max_loss
from failclosed.rails.bounded_loss.occ import SymbolError, parse_instrument, underlying_of
from failclosed.rails.bounded_loss.types import (
    OPTION_MULTIPLIER,
    AccountSnapshot,
    Instrument,
    OptionContract,
    OrderLeg,
    Refusal,
    Right,
    Side,
    Structure,
    Verdict,
)

# Order-shape limits (illustrative, not production).
MAX_LEGS = 4
MAX_QUANTITY = 10_000
LABELS: frozenset[str] = frozenset(s.value for s in Structure)

_ZERO = Decimal(0)


class _InvalidOrderError(ValueError):
    pass


class _MixedExpiriesError(ValueError):
    pass


@dataclass(frozen=True)
class _Leg:
    instrument: Instrument
    side: Side
    quantity: int
    price: Decimal

    @property
    def signed(self) -> int:
        return self.quantity if self.side is Side.BUY else -self.quantity


@dataclass(frozen=True)
class _Held:
    instrument: Instrument
    quantity: int
    mark: Decimal


Outcome = Structure | Refusal


def _multiplier(instrument: Instrument) -> int:
    return OPTION_MULTIPLIER if isinstance(instrument, OptionContract) else 1


def _is_option(instrument: Instrument) -> bool:
    return isinstance(instrument, OptionContract)


def _refuse(refusal: Refusal, detail: str, loss: Decimal | None = None) -> Verdict:
    return Verdict(allowed=False, structure=None, refusal=refusal, max_loss_usd=loss, detail=detail)


def _parse_leg(leg: OrderLeg, index: int) -> _Leg:
    if type(leg.quantity) is not int or not 1 <= leg.quantity <= MAX_QUANTITY:
        raise _InvalidOrderError(f"leg {index}: quantity must be an integer from 1 to {MAX_QUANTITY}")
    try:
        instrument = parse_instrument(leg.symbol)
        price = to_money(leg.limit_price)
    except (SymbolError, MoneyError) as exc:
        raise _InvalidOrderError(f"leg {index}: {exc}") from exc
    if price <= 0:
        raise _InvalidOrderError(f"leg {index}: limit price must be positive")
    return _Leg(instrument=instrument, side=Side(leg.side), quantity=leg.quantity, price=price)


def _parse(legs: Sequence[OrderLeg]) -> list[_Leg]:
    if not 1 <= len(legs) <= MAX_LEGS:
        raise _InvalidOrderError(f"an order has 1 to {MAX_LEGS} legs")
    parsed = [_parse_leg(leg, i) for i, leg in enumerate(legs)]
    sides: dict[Instrument, set[Side]] = defaultdict(set)
    for leg in parsed:
        sides[leg.instrument].add(leg.side)
    if any(len(s) > 1 for s in sides.values()):
        raise _InvalidOrderError("an order cannot buy and sell the same instrument")
    return parsed


def _held_on(account: AccountSnapshot, underlying: str) -> list[_Held]:
    held: list[_Held] = []
    for holding in account.holdings:
        try:
            instrument = parse_instrument(holding.symbol)
        except SymbolError as exc:
            raise _InvalidOrderError(f"unreadable holding {holding.symbol!r}") from exc
        if underlying_of(instrument) == underlying and holding.quantity != 0:
            held.append(_Held(instrument, holding.quantity, holding.mark))
    return held


def _reduces(leg: _Leg, held: Sequence[_Held]) -> bool:
    """True if the leg only shrinks an existing position of the same instrument."""
    current = sum(h.quantity for h in held if h.instrument == leg.instrument)
    return (current > 0 and leg.side is Side.SELL and leg.quantity <= current) or (
        current < 0 and leg.side is Side.BUY and leg.quantity <= -current
    )


def check_order(
    legs: Sequence[OrderLeg],
    account: AccountSnapshot,
    *,
    max_loss_limit_usd: Decimal,
    label: str | None = None,
) -> Verdict:
    """Judge an order against the tenant's current position.

    Args:
        legs: The order legs.
        account: The tenant's cash and holdings (with current marks).
        max_loss_limit_usd: Largest worst-case loss allowed (illustrative, not production).
        label: What the caller calls the trade. Reported, never trusted.

    Returns:
        The verdict, with the worst-case loss when it is bounded.
    """
    try:
        parsed = _parse(legs)
        underlyings = {underlying_of(leg.instrument) for leg in parsed}
        if len(underlyings) != 1:
            return _refuse(Refusal.MIXED_UNDERLYINGS, f"one underlying per order, got {sorted(underlyings)}")
        held = _held_on(account, underlyings.pop())
    except _InvalidOrderError as exc:
        return _refuse(Refusal.INVALID_ORDER, str(exc))
    if all(leg.side is Side.BUY for leg in parsed):
        verdict = _judge_buys(parsed, held, max_loss_limit_usd)
    else:
        verdict = _judge_with_sells(parsed, held, account.cash_usd, max_loss_limit_usd)
    return _with_label(verdict, label)


def _with_label(verdict: Verdict, label: str | None) -> Verdict:
    if label is None:
        return verdict
    matches = verdict.allowed and verdict.structure is not None and verdict.structure.value == label
    detail = verdict.detail
    if not matches:
        detail += f" (label {label!r} ignored: judged by fill side against the current position)"
    return Verdict(verdict.allowed, verdict.structure, verdict.refusal, verdict.max_loss_usd, detail, matches)


def _allow(structure: Structure, loss: Decimal, limit: Decimal) -> Verdict:
    if loss > limit:
        return _refuse(Refusal.MAX_LOSS_OVER_LIMIT, f"max loss ${loss} exceeds the ${limit} limit", loss)
    return Verdict(True, structure, None, loss, f"{structure.value}: max loss ${loss}")


def _judge_buys(parsed: Sequence[_Leg], held: Sequence[_Held], limit: Decimal) -> Verdict:
    loss = sum((leg.quantity * _multiplier(leg.instrument) * leg.price for leg in parsed), _ZERO)
    if all(_reduces(leg, held) for leg in parsed):
        return _allow(Structure.CLOSING, loss, limit)
    if all(not _is_option(leg.instrument) for leg in parsed):
        return _allow(Structure.LONG_STOCK, loss, limit)
    if all(_is_option(leg.instrument) for leg in parsed):
        return _allow(Structure.LONG_OPTION, loss, limit)
    return _refuse(
        Refusal.UNSUPPORTED_STRUCTURE, "mixed stock and option purchases are not on the allow-list"
    )


def _resulting(parsed: Sequence[_Leg], held: Sequence[_Held]) -> list[Exposure]:
    """Current holdings plus the order's fills, on a single option expiry."""
    expiries = {leg.instrument.expiry for leg in parsed if isinstance(leg.instrument, OptionContract)}
    expiries |= {
        h.instrument.expiry for h in held if isinstance(h.instrument, OptionContract) and h.quantity < 0
    }
    if len(expiries) > 1:
        raise _MixedExpiriesError(f"one option expiry per position, got {sorted(map(str, expiries))}")
    exposures = [Exposure(leg.instrument, leg.signed, leg.price) for leg in parsed]
    for h in held:
        # A long option on another expiry is ignored: leaving out protection only makes the
        # computed loss larger, never smaller.
        if isinstance(h.instrument, OptionContract) and h.instrument.expiry not in expiries:
            continue
        exposures.append(Exposure(h.instrument, h.quantity, h.mark))
    return exposures


def _net(exposures: Iterable[Exposure]) -> dict[Instrument, int]:
    net: dict[Instrument, int] = defaultdict(int)
    for exp in exposures:
        net[exp.instrument] += exp.quantity
    return net


def _shorts(net: dict[Instrument, int], right: Right) -> list[tuple[OptionContract, int]]:
    return [
        (inst, -qty)
        for inst, qty in net.items()
        if isinstance(inst, OptionContract) and inst.right is right and qty < 0
    ]


def _unbounded_refusal(exposures: Sequence[Exposure]) -> Verdict:
    net = _net(exposures)
    calls = {c.strike for c, _ in _shorts(net, Right.CALL)}
    puts = {c.strike for c, _ in _shorts(net, Right.PUT)}
    if puts and calls & puts:
        return _refuse(Refusal.SHORT_STRADDLE, "short straddle: unbounded loss above the strike")
    if puts:
        return _refuse(Refusal.SHORT_STRANGLE, "short strangle: unbounded loss above the call strike")
    return _refuse(
        Refusal.NAKED_SHORT_CALL, "short call not covered by shares or a long call: unbounded loss"
    )


def _put_collateral(exposures: Sequence[Exposure]) -> Decimal:
    """Cash needed behind short puts that no long put covers (highest strikes first)."""
    net = _net(exposures)
    long_puts = sum(
        q for i, q in net.items() if isinstance(i, OptionContract) and i.right is Right.PUT and q > 0
    )
    required = _ZERO
    for contract, qty in sorted(_shorts(net, Right.PUT), key=lambda s: s[0].strike, reverse=True):
        covered = min(qty, long_puts)
        long_puts -= covered
        required += (qty - covered) * contract.strike * OPTION_MULTIPLIER
    return required


def _judge_with_sells(
    parsed: Sequence[_Leg], held: Sequence[_Held], cash: Decimal, limit: Decimal
) -> Verdict:
    try:
        exposures = _resulting(parsed, held)
    except _MixedExpiriesError as exc:
        return _refuse(Refusal.MIXED_EXPIRIES, str(exc))
    if sum(e.quantity for e in exposures if not _is_option(e.instrument)) < 0:
        return _refuse(Refusal.SHORT_STOCK, "the fills would leave the account short stock: unbounded loss")
    loss = max_loss(exposures)
    if loss is None:
        return _unbounded_refusal(exposures)
    collateral = _put_collateral(exposures)
    if collateral > cash:
        return _refuse(
            Refusal.NAKED_SHORT_PUT, f"short puts need ${collateral} cash behind them; ${cash} held", loss
        )
    outcome = _classify_sells(parsed, held)
    if isinstance(outcome, Refusal):
        return _refuse(outcome, f"{outcome.value} is not on the allow-list", loss)
    return _allow(outcome, loss, limit)


def _classify_sells(parsed: Sequence[_Leg], held: Sequence[_Held]) -> Outcome:
    if all(_reduces(leg, held) for leg in parsed):
        return Structure.CLOSING
    options = [leg for leg in parsed if _is_option(leg.instrument)]
    stocks = [leg for leg in parsed if not _is_option(leg.instrument)]
    if stocks:
        return _buy_write(stocks, options)
    shapes: dict[int, Callable[[list[_Leg], Sequence[_Held]], Outcome]] = {
        1: _single_short,
        2: _pair,
        3: _butterfly,
        4: _iron_condor,
    }
    return shapes[len(options)](options, held)


def _contract(leg: _Leg) -> OptionContract:
    if not isinstance(leg.instrument, OptionContract):
        raise TypeError("option leg expected")
    return leg.instrument


def _buy_write(stocks: list[_Leg], options: list[_Leg]) -> Outcome:
    if len(stocks) == 1 and len(options) == 1 and stocks[0].side is Side.BUY and options[0].side is Side.SELL:
        call = _contract(options[0])
        if call.right is Right.CALL and stocks[0].quantity >= options[0].quantity * OPTION_MULTIPLIER:
            return Structure.COVERED_CALL
    return Refusal.UNSUPPORTED_STRUCTURE


def _vertical(right: Right, long_strike: Decimal, short_strike: Decimal) -> Structure:
    # Bull call and bear put spreads pay to open; bear call and bull put spreads collect.
    debit = long_strike < short_strike if right is Right.CALL else long_strike > short_strike
    return Structure.DEBIT_SPREAD if debit else Structure.CREDIT_SPREAD


def _single_short(options: list[_Leg], held: Sequence[_Held]) -> Outcome:
    short = _contract(options[0])
    shares = sum(h.quantity for h in held if not _is_option(h.instrument))
    if short.right is Right.CALL and shares >= options[0].quantity * OPTION_MULTIPLIER:
        return Structure.COVERED_CALL
    longs = [
        h.instrument
        for h in held
        if isinstance(h.instrument, OptionContract)
        and h.quantity > 0
        and (h.instrument.right, h.instrument.expiry) == (short.right, short.expiry)
    ]
    if longs:
        nearest = min(longs, key=lambda c: abs(c.strike - short.strike))
        return _vertical(short.right, nearest.strike, short.strike)
    return Structure.CASH_SECURED_PUT if short.right is Right.PUT else Refusal.NAKED_SHORT_CALL


def _pair(options: list[_Leg], held: Sequence[_Held]) -> Outcome:
    a, b = (_contract(leg) for leg in options)
    if a.expiry != b.expiry:
        return Refusal.MIXED_EXPIRIES
    sides = {leg.side for leg in options}
    if sides == {Side.SELL}:
        if a.right is b.right:
            return Refusal.UNSUPPORTED_STRUCTURE
        return Refusal.SHORT_STRADDLE if a.strike == b.strike else Refusal.SHORT_STRANGLE
    if a.right is not b.right or options[0].quantity != options[1].quantity:
        return Refusal.UNSUPPORTED_STRUCTURE
    buy, sell = sorted(options, key=lambda leg: leg.side is Side.SELL)
    return _vertical(a.right, _contract(buy).strike, _contract(sell).strike)


def _butterfly(options: list[_Leg], held: Sequence[_Held]) -> Outcome:
    legs = sorted(options, key=lambda leg: _contract(leg).strike)
    contracts = [_contract(leg) for leg in legs]
    same = len({(c.right, c.expiry) for c in contracts}) == 1
    q = legs[0].quantity
    shape = [(leg.side, leg.quantity) for leg in legs] == [(Side.BUY, q), (Side.SELL, 2 * q), (Side.BUY, q)]
    return Structure.BUTTERFLY if same and shape else Refusal.UNSUPPORTED_STRUCTURE


def _iron_condor(options: list[_Leg], held: Sequence[_Held]) -> Outcome:
    legs = sorted(options, key=lambda leg: (_contract(leg).right is Right.CALL, _contract(leg).strike))
    contracts = [_contract(leg) for leg in legs]
    rights = [c.right for c in contracts] == [Right.PUT, Right.PUT, Right.CALL, Right.CALL]
    sides = [leg.side for leg in legs] == [Side.BUY, Side.SELL, Side.SELL, Side.BUY]
    one_size = len({leg.quantity for leg in legs}) == 1
    one_expiry = len({c.expiry for c in contracts}) == 1
    ordered = contracts[1].strike <= contracts[2].strike
    if rights and sides and one_size and one_expiry and ordered:
        return Structure.IRON_CONDOR
    return Refusal.UNSUPPORTED_STRUCTURE
