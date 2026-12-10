"""Bounded-loss validator: judge the position an order would leave, never the order alone.

The order is judged by what its fills would do to the tenant's CURRENT position on the
order's underlying, never by what the caller calls it. A "covered call" with no shares
behind it is a naked short call; a "close" with nothing to close opens a short.

Steps:

1. Read every input or refuse: each leg (OSI parser for options), the limit, the cash and
   every holding. A NaN or infinity, a negative limit or mark, a fractional quantity or an
   unreadable symbol is refused, never computed around. One underlying per order.
2. Build the position before the order (holdings on the underlying at current marks) and
   the resulting position (the same holdings plus the order's fills at their limit prices).
3. Refuse a resulting position that is short stock or can lose without limit (naked calls,
   short straddles and strangles), and short puts without cash behind them when the order
   sells a put or adds to the cash they need.
4. Name the structure. Anything not on the allow-list is refused: unknown shapes fail closed.
5. Allow when the resulting position's worst-case loss is within the tenant's limit
   (illustrative, not production), or when the order does not increase the worst-case loss
   of the position before it, so an account over its limit can still reduce its risk. If
   the position before could lose without limit, the order must also fit the limit on
   its own.

Expiries: a position is valued at one option expiry. An order that sells and trades more
than one expiry (a calendar or a diagonal) is refused, and so is a resulting position net
short on more than one expiry. Options held net long on any other expiry count as expiring
worthless, which can only overstate the loss; the exception in step 5 then does not apply,
because the before and after losses are no longer exact.

Arithmetic runs in a Decimal context that traps rounding: an amount too large or too
precise to compute exactly is refused, never rounded.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    Context,
    Decimal,
    DecimalException,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
    localcontext,
)

from failclosed.core.decimal_money import MoneyError, to_money, to_non_negative_money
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

# Significant digits for loss arithmetic (illustrative, not production). An operation that
# would round at this precision raises instead, and the order is refused.
_PRECISION = 50
_EXACT = Context(prec=_PRECISION, traps=[InvalidOperation, DivisionByZero, Overflow, Inexact])
_ROUNDING = Context(prec=_PRECISION, traps=[InvalidOperation, DivisionByZero, Overflow])

_ZERO = Decimal(0)
_CENT = Decimal("0.01")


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

    @property
    def exposure(self) -> Exposure:
        return Exposure(self.instrument, self.quantity, self.mark)


@dataclass(frozen=True)
class _Book:
    """The account as read: finite cash and every non-zero holding, on every underlying."""

    cash: Decimal
    held: tuple[_Held, ...]


Outcome = Structure | Refusal


def _is_option(instrument: Instrument) -> bool:
    return isinstance(instrument, OptionContract)


def _cents_up(amount: Decimal) -> Decimal:
    """A loss in whole cents, rounded up: a reported loss is never smaller than the real one."""
    return amount.quantize(_CENT, rounding=ROUND_CEILING, context=_ROUNDING)


def _usd(amount: Decimal, rounding: str = ROUND_CEILING) -> str:
    shown = amount.quantize(_CENT, rounding=rounding, context=_ROUNDING)
    return f"${shown.copy_abs() if shown.is_zero() else shown}"  # never "$-0.00"


def _refuse(refusal: Refusal, detail: str, loss: Decimal | None = None) -> Verdict:
    shown = None if loss is None else _cents_up(loss)
    return Verdict(allowed=False, structure=None, refusal=refusal, max_loss_usd=shown, detail=detail)


def _money(value: Decimal, what: str, *, allow_negative: bool) -> Decimal:
    try:
        return to_money(value) if allow_negative else to_non_negative_money(value)
    except MoneyError as exc:
        raise _InvalidOrderError(f"{what}: {exc}") from exc


def _instrument(symbol: str, what: str) -> Instrument:
    if not isinstance(symbol, str):
        raise _InvalidOrderError(f"{what}: the symbol must be text")
    try:
        return parse_instrument(symbol)
    except SymbolError as exc:
        raise _InvalidOrderError(f"{what}: {exc}") from exc


def _parse_leg(leg: OrderLeg, index: int) -> _Leg:
    what = f"leg {index}"
    if type(leg.quantity) is not int or not 1 <= leg.quantity <= MAX_QUANTITY:
        raise _InvalidOrderError(f"{what}: quantity must be an integer from 1 to {MAX_QUANTITY}")
    try:
        side = Side(leg.side)
    except ValueError as exc:
        raise _InvalidOrderError(f"{what}: side must be buy or sell") from exc
    instrument = _instrument(leg.symbol, what)
    price = _money(leg.limit_price, what, allow_negative=True)
    if price <= 0:
        raise _InvalidOrderError(f"{what}: limit price must be positive")
    return _Leg(instrument=instrument, side=side, quantity=leg.quantity, price=price)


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


def _read_account(account: AccountSnapshot) -> _Book:
    """Read the whole snapshot, every underlying: one unreadable holding means the state is unknown."""
    cash = _money(account.cash_usd, "cash", allow_negative=True)
    held: list[_Held] = []
    for index, holding in enumerate(account.holdings):
        what = f"holding {index}"
        if type(holding.quantity) is not int:
            raise _InvalidOrderError(f"{what}: quantity must be an integer")
        instrument = _instrument(holding.symbol, what)
        mark = _money(holding.mark, f"{what} mark", allow_negative=False)
        if holding.quantity != 0:
            held.append(_Held(instrument, holding.quantity, mark))
    return _Book(cash=cash, held=tuple(held))


def check_order(
    legs: Sequence[OrderLeg],
    account: AccountSnapshot,
    *,
    max_loss_limit_usd: Decimal,
    label: str | None = None,
) -> Verdict:
    """Judge an order by the position it would leave on its underlying.

    Args:
        legs: The order legs.
        account: The tenant's cash and holdings (with current marks).
        max_loss_limit_usd: Largest worst-case loss allowed for the resulting position
            (illustrative, not production). An order over it is still allowed when it does
            not increase the worst-case loss of the position before it.
        label: What the caller calls the trade. Reported, never trusted.

    Returns:
        The verdict, with the resulting position's worst-case loss in cents (rounded up)
        when it is bounded. Bad input is a refusal, never an exception.
    """
    try:
        with localcontext(_EXACT):
            verdict = _check(legs, account, max_loss_limit_usd)
    except DecimalException as exc:
        verdict = _refuse(
            Refusal.INVALID_ORDER,
            f"amounts too large or too precise to compute exactly ({type(exc).__name__})",
        )
    return _with_label(verdict, label)


def _check(legs: Sequence[OrderLeg], account: AccountSnapshot, limit_usd: Decimal) -> Verdict:
    try:
        parsed = _parse(legs)
        book = _read_account(account)
        limit = _money(limit_usd, "max loss limit", allow_negative=False)
    except _InvalidOrderError as exc:
        return _refuse(Refusal.INVALID_ORDER, str(exc))
    underlyings = {underlying_of(leg.instrument) for leg in parsed}
    if len(underlyings) != 1:
        return _refuse(Refusal.MIXED_UNDERLYINGS, f"one underlying per order, got {sorted(underlyings)}")
    expiries = {leg.instrument.expiry for leg in parsed if isinstance(leg.instrument, OptionContract)}
    if len(expiries) > 1 and any(leg.side is Side.SELL for leg in parsed):
        return _refuse(
            Refusal.MIXED_EXPIRIES,
            f"calendars and diagonals are not on the allow-list: an order that sells trades one "
            f"option expiry, got {_dates(expiries)}",
        )
    return _judge(parsed, book, underlyings.pop(), limit)


def _with_label(verdict: Verdict, label: str | None) -> Verdict:
    if label is None:
        return verdict
    matches = verdict.allowed and verdict.structure is not None and verdict.structure.value == label
    detail = verdict.detail
    if not matches:
        detail += f" (label {label!r} ignored: judged by fill side against the current position)"
    return Verdict(verdict.allowed, verdict.structure, verdict.refusal, verdict.max_loss_usd, detail, matches)


def _dates(expiries: Iterable[date]) -> list[str]:
    return sorted(map(str, expiries))


def _net(exposures: Iterable[Exposure]) -> dict[Instrument, int]:
    net: dict[Instrument, int] = defaultdict(int)
    for exp in exposures:
        net[exp.instrument] += exp.quantity
    return net


def _option_expiries(exposures: Iterable[Exposure]) -> set[date]:
    """Expiries of the options a position holds (net of fills that close them)."""
    return {i.expiry for i, q in _net(exposures).items() if isinstance(i, OptionContract) and q != 0}


def _at_one_expiry(exposures: Sequence[Exposure]) -> tuple[list[Exposure], list[Exposure]]:
    """Split a position into what is valued at one expiry and the long options written off.

    The expiry is the one the net short options are on, else the earliest one held. Every
    option on another expiry is then held net long (or flat) and counts as worthless.

    Raises:
        _MixedExpiriesError: Net short options on more than one expiry.
    """
    net = _net(exposures)
    short_expiries = {i.expiry for i, q in net.items() if isinstance(i, OptionContract) and q < 0}
    if len(short_expiries) > 1:
        raise _MixedExpiriesError(
            f"the resulting position would be short options on more than one expiry: {_dates(short_expiries)}"
        )
    horizon = min(short_expiries or _option_expiries(exposures), default=None)
    valued: list[Exposure] = []
    written_off: list[Exposure] = []
    for exp in exposures:
        other = isinstance(exp.instrument, OptionContract) and exp.instrument.expiry != horizon
        (written_off if other else valued).append(exp)
    return valued, written_off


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
        Refusal.NAKED_SHORT_CALL,
        "the resulting position would hold a short call that no shares or long call on the same "
        "expiry cover: unbounded loss",
    )


def _put_collateral(exposures: Iterable[Exposure]) -> Decimal:
    """Cash needed behind short puts that no long put of the same root and expiry covers.

    Counted across every underlying, since the same cash cannot secure two puts; long puts
    cover the highest short strikes first.
    """
    puts: dict[tuple[str, date], list[tuple[OptionContract, int]]] = defaultdict(list)
    for inst, qty in _net(exposures).items():
        if isinstance(inst, OptionContract) and inst.right is Right.PUT and qty != 0:
            puts[(inst.root, inst.expiry)].append((inst, qty))
    required = _ZERO
    for group in puts.values():
        long_puts = sum(qty for _, qty in group if qty > 0)
        shorts = sorted(((c, -q) for c, q in group if q < 0), key=lambda s: s[0].strike, reverse=True)
        for contract, qty in shorts:
            covered = min(qty, long_puts)
            long_puts -= covered
            required += (qty - covered) * contract.strike * OPTION_MULTIPLIER
    return required


def _judge(parsed: Sequence[_Leg], book: _Book, underlying: str, limit: Decimal) -> Verdict:
    held = [h for h in book.held if underlying_of(h.instrument) == underlying]
    fills = [Exposure(leg.instrument, leg.signed, leg.price) for leg in parsed]
    before = [h.exposure for h in held]
    after = before + fills
    try:
        valued, written_off = _at_one_expiry(after)
    except _MixedExpiriesError as exc:
        return _refuse(Refusal.MIXED_EXPIRIES, str(exc))
    if sum(e.quantity for e in after if not _is_option(e.instrument)) < 0:
        return _refuse(Refusal.SHORT_STOCK, "the resulting position would be short stock: unbounded loss")
    loss = max_loss(valued, written_off=written_off)
    if loss is None:
        return _unbounded_refusal(valued)
    everything = [h.exposure for h in book.held]
    collateral = _put_collateral(everything + fills)
    if collateral > book.cash and (_sells_puts(parsed) or collateral > _put_collateral(everything)):
        return _refuse(
            Refusal.NAKED_SHORT_PUT,
            f"short puts need {_usd(collateral)} cash behind them; {_usd(book.cash, ROUND_FLOOR)} held",
            loss,
        )
    outcome = _classify(parsed, held)
    if isinstance(outcome, Refusal):
        return _refuse(outcome, f"{outcome.value} is not on the allow-list", loss)
    exact = len(_option_expiries(before) | _option_expiries(after)) <= 1
    return _against_limit(outcome, loss, limit, before if exact else None, fills)


def _sells_puts(parsed: Sequence[_Leg]) -> bool:
    """True if any leg sells a put.

    Long puts cover short puts whatever their strikes, so an order that sells a put can
    lower the cash measure while adding real risk. Such an order is never let through on
    "it needs no more cash than before"; only an order that sells no puts is.
    """
    sold = (leg.instrument for leg in parsed if leg.side is Side.SELL)
    return any(isinstance(inst, OptionContract) and inst.right is Right.PUT for inst in sold)


def _against_limit(
    structure: Structure,
    loss: Decimal,
    limit: Decimal,
    before: Sequence[Exposure] | None,
    fills: Sequence[Exposure],
) -> Verdict:
    """Allow within the limit, or over it when the order does not increase the worst-case loss.

    ``before`` is the position before the order, or ``None`` when its loss cannot be
    compared exactly (options on more than one expiry): then only the limit applies.

    When the position before could lose without limit, any bounded result is "less", so
    that comparison alone would let one stray short share or naked call switch the limit
    off for the underlying. The order is then allowed over the limit only if it can lose no
    more than the limit on its own: buying back the short or buying a call above it passes,
    buying ten thousand shares to cover one short share does not.
    """
    shown, cap = _usd(loss), _usd(limit, ROUND_FLOOR)
    if loss <= limit:
        return _allow(structure, loss, f"max loss {shown}, within the {cap} limit")
    over = f"max loss {shown} exceeds the {cap} limit"
    if before is None:
        return _refuse(
            Refusal.MAX_LOSS_OVER_LIMIT,
            f"{over}; options on more than one expiry, so it is not compared with the position before",
            loss,
        )
    previous = max_loss(before)
    if previous is None:
        alone = max_loss(fills)
        unbounded = "the position before this order could lose without limit"
        if alone is not None and alone <= limit:
            fits = f"{over}, but {unbounded} and this order alone can lose {_usd(alone)}"
            return _allow(structure, loss, fits)
        opened = "without limit" if alone is None else _usd(alone)
        return _refuse(
            Refusal.MAX_LOSS_OVER_LIMIT,
            f"{over}; {unbounded}, but this order alone can lose {opened}, more than the limit",
            loss,
        )
    if loss <= previous:
        return _allow(structure, loss, f"{over}, but is not more than the {_usd(previous)} before this order")
    return _refuse(Refusal.MAX_LOSS_OVER_LIMIT, f"{over} and the {_usd(previous)} before this order", loss)


def _allow(structure: Structure, loss: Decimal, detail: str) -> Verdict:
    return Verdict(True, structure, None, _cents_up(loss), f"{structure.value}: {detail}")


def _closes(parsed: Sequence[_Leg], held: Sequence[_Held]) -> bool:
    """True if the order only shrinks existing positions, instrument by instrument."""
    current: dict[Instrument, int] = defaultdict(int)
    for h in held:
        current[h.instrument] += h.quantity
    change: dict[Instrument, int] = defaultdict(int)
    for leg in parsed:
        change[leg.instrument] += leg.signed
    return all(current[i] * delta < 0 and abs(delta) <= abs(current[i]) for i, delta in change.items())


def _classify(parsed: Sequence[_Leg], held: Sequence[_Held]) -> Outcome:
    if _closes(parsed, held):
        return Structure.CLOSING
    options = [leg for leg in parsed if _is_option(leg.instrument)]
    stocks = [leg for leg in parsed if not _is_option(leg.instrument)]
    if all(leg.side is Side.BUY for leg in parsed):
        return _purchase(stocks, options)
    if stocks:
        return _buy_write(stocks, options)
    shapes: dict[int, Callable[[list[_Leg], Sequence[_Held]], Outcome]] = {
        1: _single_short,
        2: _pair,
        3: _butterfly,
        4: _iron_condor,
    }
    return shapes[len(options)](options, held)


def _purchase(stocks: list[_Leg], options: list[_Leg]) -> Outcome:
    if not options:
        return Structure.LONG_STOCK
    if not stocks:
        return Structure.LONG_OPTION
    # Stock and options bought in one order (a married put, say) are not on the allow-list;
    # sent as two orders, each is judged on its own.
    return Refusal.UNSUPPORTED_STRUCTURE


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
