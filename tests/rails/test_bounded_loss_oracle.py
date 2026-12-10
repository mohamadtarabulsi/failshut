"""Bounded loss against an independent payoff oracle.

The oracle shares no code with the validator. It writes its own OSI symbols, prices the
position before and after an order at expiry by brute force over a dense grid of
underlying prices (from zero to three times the highest strike), and finds the slope as
the price goes to infinity from two far-away prices. Every price here is in whole cents
and every strike is on the grid, so the grid minimum is the exact worst case.

A seeded generator builds a few thousand orders against random holdings: calls and puts,
long and short, stock legs, several strikes and quantities, one expiry.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from functools import cache

import pytest

from failclosed.rails.bounded_loss import (
    AccountSnapshot,
    Holding,
    OrderLeg,
    Refusal,
    Side,
    Verdict,
    check_order,
)

ROOT = "ALFA"
YYMMDD = "260220"
STRIKES = tuple(range(80, 125, 5))  # dollars
GRID_STEP = 50  # cents
GRID = tuple(range(0, 3 * max(STRIKES) * 100 + 1, GRID_STEP))  # cents
FAR = 10**9  # cents: far beyond every strike
SEEDS = (11, 23, 37, 41)
CASES_PER_SEED = 750
LIMITS = (0, 1_000, 4_000, 25_000)  # dollars; example values (illustrative, not production)
CASH = (0, 2_500, 10_000, 1_000_000)  # dollars


@dataclass(frozen=True)
class Inst:
    """Stock (``right`` is None) or an option on ROOT at YYMMDD."""

    right: str | None
    strike: int = 0  # dollars

    @property
    def symbol(self) -> str:
        if self.right is None:
            return ROOT
        return f"{ROOT:<6}{YYMMDD}{self.right}{self.strike * 1000:08d}"

    @property
    def multiplier(self) -> int:
        return 1 if self.right is None else 100


STOCK = Inst(None)


@dataclass(frozen=True)
class Trade:
    """A signed quantity at a price in cents: a holding at its mark, or a fill."""

    inst: Inst
    qty: int
    cents: int


# --------------------------------------------------------------------------- oracle


def _payoff(inst: Inst, spot: int) -> int:
    if inst.right is None:
        return spot
    strike = inst.strike * 100
    return max(spot - strike, 0) if inst.right == "C" else max(strike - spot, 0)


@cache
def _payoffs(inst: Inst) -> tuple[int, ...]:
    return tuple(_payoff(inst, spot) for spot in GRID)


def _pnl_at(trades: list[Trade], spot: int) -> int:
    return sum(t.qty * t.inst.multiplier * (_payoff(t.inst, spot) - t.cents) for t in trades)


def oracle_max_loss(trades: list[Trade]) -> int | None:
    """Worst-case loss in cents at expiry, or None when it is unbounded."""
    if _pnl_at(trades, FAR + 1) - _pnl_at(trades, FAR) < 0:
        return None
    weights: Counter[Inst] = Counter()
    cost = 0
    for t in trades:
        weights[t.inst] += t.qty * t.inst.multiplier
        cost += t.qty * t.inst.multiplier * t.cents
    pnl = [-cost] * len(GRID)
    for inst, weight in weights.items():
        if weight:
            pnl = [p + weight * v for p, v in zip(pnl, _payoffs(inst), strict=True)]
    return max(0, -min(pnl))


# --------------------------------------------------------------------------- generator


def _stock_cents(rng: random.Random) -> int:
    return rng.randrange(8_000, 12_001)


def _option_cents(rng: random.Random) -> int:
    return rng.choice((rng.randrange(5, 100), rng.randrange(100, 2_000)))


def _option(rng: random.Random, right: str | None = None) -> Inst:
    return Inst(right or rng.choice("CP"), rng.choice(STRIKES))


def _holdings(rng: random.Random) -> list[Trade]:
    held = []
    if rng.random() < 0.6:
        held.append(Trade(STOCK, rng.choice((50, 100, 100, 200, 300, -100)), _stock_cents(rng)))
    for _ in range(rng.choice((0, 0, 1, 1, 2, 3))):
        held.append(Trade(_option(rng), rng.choice((-2, -1, 1, 1, 2)), _option_cents(rng)))
    return held


def _fill(inst: Inst, qty: int, rng: random.Random) -> Trade:
    return Trade(inst, qty, _stock_cents(rng) if inst.right is None else _option_cents(rng))


def _random_legs(rng: random.Random, held: list[Trade]) -> list[Trade]:
    legs = []
    for _ in range(rng.randint(1, 4)):
        inst = STOCK if rng.random() < 0.2 else _option(rng)
        size = rng.randint(1, 300) if inst.right is None else rng.randint(1, 3)
        legs.append(_fill(inst, rng.choice((size, -size)), rng))
    return legs


def _vertical(rng: random.Random, held: list[Trade]) -> list[Trade]:
    right = rng.choice("CP")
    low, high = sorted(rng.sample(STRIKES, 2))
    qty = rng.randint(1, 3)
    sign = rng.choice((1, -1))
    return [_fill(Inst(right, low), sign * qty, rng), _fill(Inst(right, high), -sign * qty, rng)]


def _condor_or_butterfly(rng: random.Random, held: list[Trade]) -> list[Trade]:
    qty = rng.randint(1, 3)
    if rng.random() < 0.5:
        p1, p2, c1, c2 = sorted(rng.sample(STRIKES, 4))
        legs = [(Inst("P", p1), qty), (Inst("P", p2), -qty), (Inst("C", c1), -qty), (Inst("C", c2), qty)]
    else:
        right = rng.choice("CP")
        mid = rng.choice(STRIKES[1:-1])
        legs = [(Inst(right, mid - 5), qty), (Inst(right, mid), -2 * qty), (Inst(right, mid + 5), qty)]
    return [_fill(inst, q, rng) for inst, q in legs]


def _single_short(rng: random.Random, held: list[Trade]) -> list[Trade]:
    legs = [_fill(_option(rng), -rng.randint(1, 3), rng)]
    if rng.random() < 0.4:
        legs.append(_fill(STOCK, 100 * rng.randint(1, 3), rng))
    return legs


def _against_holdings(rng: random.Random, held: list[Trade]) -> list[Trade]:
    if not held:
        return _random_legs(rng, held)
    legs = []
    for h in rng.sample(held, min(len(held), rng.randint(1, 2))):
        size = abs(h.qty)
        qty = rng.choice((size, max(1, size // 2), size + rng.randint(1, 100 if h.inst.right is None else 2)))
        legs.append(_fill(h.inst, -qty if h.qty > 0 else qty, rng))
    return legs


def _stock_or_longs(rng: random.Random, held: list[Trade]) -> list[Trade]:
    if rng.random() < 0.5:
        return [_fill(STOCK, rng.choice((1, -1)) * rng.randint(1, 300), rng)]
    legs = [_fill(_option(rng), rng.randint(1, 3), rng)]
    if rng.random() < 0.2:
        legs.append(_fill(STOCK, rng.randint(1, 200), rng))
    return legs


ORDERS = (_random_legs, _vertical, _condor_or_butterfly, _single_short, _against_holdings, _stock_or_longs)


def _snapshot(rng: random.Random, held: list[Trade]) -> AccountSnapshot:
    holdings = [Holding(t.inst.symbol, t.qty, Decimal(t.cents).scaleb(-2)) for t in held]
    if rng.random() < 0.3:
        # Another underlying: it never counts toward ALFA's loss (its short put does need cash).
        holdings.append(Holding("BRVO", 50, Decimal("45.00")))
        holdings.append(Holding("BRVO  260220P00040000", -1, Decimal("1.10")))
    rng.shuffle(holdings)
    return AccountSnapshot(Decimal(rng.choice(CASH)), tuple(holdings))


def _legs(order: list[Trade]) -> list[OrderLeg]:
    return [
        OrderLeg(t.inst.symbol, Side.BUY if t.qty > 0 else Side.SELL, abs(t.qty), Decimal(t.cents).scaleb(-2))
        for t in order
    ]


def _cents(amount: Decimal) -> int:
    scaled = amount.scaleb(2)
    assert scaled == scaled.to_integral_value(), f"{amount} is not in whole cents"
    return int(scaled)


# --------------------------------------------------------------------------- properties


UNBOUNDED_KINDS = {Refusal.NAKED_SHORT_CALL, Refusal.SHORT_STRADDLE, Refusal.SHORT_STRANGLE}


def _check_against_oracle(
    verdict: Verdict, before: int | None, after: int | None, limit: int, alone: int | None
) -> str:
    """Assert the verdict agrees with the oracle; return the case's category for coverage.

    ``alone`` is the order's own worst-case loss. Over the limit, an order may only reduce
    risk; when the position before was unbounded, it must also fit the limit on its own.
    """
    fits_alone = alone is not None and alone <= limit * 100
    if after is None:
        assert not verdict.allowed, f"allowed an unbounded position: {verdict}"
    if verdict.max_loss_usd is not None:
        assert after is not None, f"reported a bounded loss for an unbounded position: {verdict}"
        reported = _cents(verdict.max_loss_usd)
        assert after <= reported < after + 1, f"oracle {after} cents, reported {verdict.max_loss_usd}"
    if verdict.refusal in UNBOUNDED_KINDS and verdict.max_loss_usd is None:
        assert after is None, f"called a bounded position unbounded: {verdict}"
    if verdict.allowed:
        assert after is not None
        assert verdict.max_loss_usd is not None
        reduces = fits_alone if before is None else after <= before
        assert after <= limit * 100 or reduces, f"over the limit and adds risk: {verdict}"
        return "allowed within limit" if after <= limit * 100 else "allowed, reduces risk"
    if verdict.refusal is Refusal.MAX_LOSS_OVER_LIMIT:
        assert after is not None
        assert after > limit * 100, verdict
        if before is None:
            assert not fits_alone, f"refused although the order fits the limit on its own: {verdict}"
        else:
            assert after > before, f"refused although it does not add risk: {verdict}"
        return "refused over limit"
    return "refused unbounded" if after is None else "refused other"


def test_check_order_agrees_with_the_payoff_oracle() -> None:
    seen: Counter[str] = Counter()
    for seed in SEEDS:
        rng = random.Random(seed)
        for _ in range(CASES_PER_SEED):
            held = _holdings(rng)
            order = rng.choice(ORDERS)(rng, held)
            account = _snapshot(rng, held)
            limit = rng.choice(LIMITS)
            verdict = check_order(_legs(order), account, max_loss_limit_usd=Decimal(limit))
            before, after = oracle_max_loss(held), oracle_max_loss(held + order)
            seen[_check_against_oracle(verdict, before, after, limit, oracle_max_loss(order))] += 1
    # The generator must reach every outcome, or the properties above prove little.
    for category in (
        "allowed within limit",
        "allowed, reduces risk",
        "refused over limit",
        "refused unbounded",
        "refused other",
    ):
        assert seen[category] >= 50, seen


def test_the_oracle_itself_on_known_positions() -> None:
    call = Inst("C", 105)
    assert oracle_max_loss([Trade(STOCK, 100, 10_000)]) == 1_000_000
    assert oracle_max_loss([Trade(call, -1, 200)]) is None
    assert oracle_max_loss([Trade(STOCK, 100, 10_000), Trade(call, -1, 200)]) == 980_000
    assert oracle_max_loss([Trade(Inst("P", 50), -1, 120)]) == 488_000
    assert oracle_max_loss([Trade(STOCK, -1, 10_000)]) is None


# --------------------------------------------------------------------------- regressions

HUNDRED_SHARES = [Trade(STOCK, 100, 10_000)]
TIGHT_LIMIT = 4_000  # dollars, below the 10,000 the shares can lose (illustrative, not production)


def _judge(order: list[Trade]) -> tuple[Verdict, int | None, int | None]:
    account = AccountSnapshot(Decimal(0), (Holding(ROOT, 100, Decimal("100.00")),))
    verdict = check_order(_legs(order), account, max_loss_limit_usd=Decimal(TIGHT_LIMIT))
    before, after = oracle_max_loss(HUNDRED_SHARES), oracle_max_loss(HUNDRED_SHARES + order)
    _check_against_oracle(verdict, before, after, TIGHT_LIMIT, oracle_max_loss(order))
    return verdict, before, after


def test_buying_more_of_a_held_stock_is_judged_on_the_whole_position() -> None:
    verdict, before, after = _judge([Trade(STOCK, 39, 10_000)])
    assert (before, after) == (1_000_000, 1_390_000)
    assert verdict.refusal is Refusal.MAX_LOSS_OVER_LIMIT
    assert verdict.max_loss_usd == Decimal("13900.00")


def test_selling_half_of_a_held_stock_over_the_limit_is_allowed_because_it_reduces_risk() -> None:
    verdict, before, after = _judge([Trade(STOCK, -50, 10_000)])
    assert (before, after) == (1_000_000, 500_000)
    assert verdict.allowed, verdict.detail
    assert verdict.structure is not None
    assert verdict.structure.value == "closing"
    assert verdict.max_loss_usd == Decimal("5000.00")


def test_a_covered_call_over_the_limit_is_allowed_because_it_reduces_risk() -> None:
    verdict, before, after = _judge([Trade(Inst("C", 105), -1, 100)])
    assert (before, after) == (1_000_000, 990_000)
    assert verdict.allowed, verdict.detail
    assert verdict.structure is not None
    assert verdict.structure.value == "covered_call"
    assert verdict.max_loss_usd == Decimal("9900.00")


@pytest.mark.parametrize(
    ("order", "allowed"),
    [
        ([Trade(Inst("P", 95), 1, 200)], True),  # a protective put: 700 left, under the limit
        ([Trade(STOCK, -100, 9_000)], True),  # sold 10 under the mark: 1,000 locked in
        ([Trade(STOCK, -150, 10_000)], False),  # crosses to short stock
    ],
)
def test_more_orders_on_the_held_shares(order: list[Trade], allowed: bool) -> None:
    verdict, _, _ = _judge(order)
    assert verdict.allowed is allowed, verdict.detail
