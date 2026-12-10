"""Bounded loss: allowed structures, banned structures, and judging by fill side."""

from datetime import date
from decimal import Decimal

import pytest

from failclosed.rails.bounded_loss import (
    AccountSnapshot,
    Holding,
    OptionContract,
    OrderLeg,
    Refusal,
    Right,
    Side,
    Structure,
    SymbolError,
    check_order,
    format_osi,
    parse_osi,
)

EXP = date(2026, 2, 20)
LIMIT = Decimal("25000")
FLAT = AccountSnapshot(cash_usd=Decimal("0"), holdings=())


def osi(right: str, strike: int, expiry: date = EXP, root: str = "ALFA") -> str:
    return format_osi(OptionContract(root, expiry, Right(right), Decimal(strike)))


def buy(symbol: str, qty: int, price: str) -> OrderLeg:
    return OrderLeg(symbol, Side.BUY, qty, Decimal(price))


def sell(symbol: str, qty: int, price: str) -> OrderLeg:
    return OrderLeg(symbol, Side.SELL, qty, Decimal(price))


def account(cash: str = "0", *holdings: tuple[str, int, str]) -> AccountSnapshot:
    return AccountSnapshot(Decimal(cash), tuple(Holding(s, q, Decimal(m)) for s, q, m in holdings))


def test_osi_round_trip_and_compact_form() -> None:
    contract = parse_osi("ALFA  260220C00105500")
    assert contract == OptionContract("ALFA", EXP, Right.CALL, Decimal("105.5"))
    assert format_osi(contract) == "ALFA  260220C00105500"
    assert parse_osi("ALFA260220C00105500") == contract


@pytest.mark.parametrize(
    "symbol",
    ["ALFA  261320C00105000", "ALFA  260220X00105000", "ALFA 260220C00105000", "ALFA260220C00000000", "alfa"],
)
def test_osi_rejects_malformed_symbols(symbol: str) -> None:
    with pytest.raises(SymbolError):
        parse_osi(symbol)


@pytest.mark.parametrize(
    ("legs", "acct", "structure", "max_loss"),
    [
        ([buy("ALFA", 100, "100")], FLAT, Structure.LONG_STOCK, "10000"),
        ([buy(osi("C", 105), 2, "1.50")], FLAT, Structure.LONG_OPTION, "300"),
        (
            [buy(osi("C", 100), 1, "3.00"), sell(osi("C", 105), 1, "1.00")],
            FLAT,
            Structure.DEBIT_SPREAD,
            "200",
        ),
        (
            [sell(osi("P", 100), 1, "2.50"), buy(osi("P", 95), 1, "1.00")],
            FLAT,
            Structure.CREDIT_SPREAD,
            "350",
        ),
        (
            [
                buy(osi("P", 90), 1, "0.50"),
                sell(osi("P", 95), 1, "1.50"),
                sell(osi("C", 105), 1, "1.50"),
                buy(osi("C", 110), 1, "0.50"),
            ],
            FLAT,
            Structure.IRON_CONDOR,
            "300",
        ),
        (
            [buy(osi("C", 95), 1, "6.00"), sell(osi("C", 100), 2, "3.00"), buy(osi("C", 105), 1, "1.00")],
            FLAT,
            Structure.BUTTERFLY,
            "100",
        ),
        (
            [sell(osi("C", 105), 1, "2.00")],
            account("0", ("ALFA", 100, "100")),
            Structure.COVERED_CALL,
            "9800",
        ),
        ([buy("ALFA", 100, "100"), sell(osi("C", 105), 1, "2.00")], FLAT, Structure.COVERED_CALL, "9800"),
        ([sell(osi("P", 50), 1, "1.20")], account("5000"), Structure.CASH_SECURED_PUT, "4880"),
    ],
)
def test_allowed_structures_with_exact_max_loss(
    legs: list[OrderLeg], acct: AccountSnapshot, structure: Structure, max_loss: str
) -> None:
    verdict = check_order(legs, acct, max_loss_limit_usd=LIMIT)
    assert verdict.allowed, verdict.detail
    assert verdict.structure is structure
    assert verdict.max_loss_usd == Decimal(max_loss)


@pytest.mark.parametrize(
    ("legs", "acct", "refusal", "bounded"),
    [
        ([sell(osi("C", 105), 1, "2.00")], FLAT, Refusal.NAKED_SHORT_CALL, False),
        ([sell("ALFA", 100, "100")], FLAT, Refusal.SHORT_STOCK, False),
        (
            [sell(osi("C", 100), 1, "3"), sell(osi("P", 100), 1, "3")],
            account("1000000"),
            Refusal.SHORT_STRADDLE,
            False,
        ),
        (
            [sell(osi("C", 110), 1, "1"), sell(osi("P", 90), 1, "1")],
            account("1000000"),
            Refusal.SHORT_STRANGLE,
            False,
        ),
        ([sell(osi("P", 50), 1, "1.20")], account("4999.99"), Refusal.NAKED_SHORT_PUT, True),
    ],
)
def test_banned_structures_are_refused(
    legs: list[OrderLeg], acct: AccountSnapshot, refusal: Refusal, bounded: bool
) -> None:
    verdict = check_order(legs, acct, max_loss_limit_usd=LIMIT)
    assert not verdict.allowed
    assert verdict.refusal is refusal
    assert (verdict.max_loss_usd is not None) is bounded


def test_covered_straddle_is_still_a_short_straddle() -> None:
    covered = account("1000000", ("ALFA", 100, "100"))
    verdict = check_order(
        [sell(osi("C", 100), 1, "3"), sell(osi("P", 100), 1, "3")], covered, max_loss_limit_usd=LIMIT
    )
    assert verdict.refusal is Refusal.SHORT_STRADDLE


def test_label_is_ignored_a_covered_call_without_shares_is_naked() -> None:
    verdict = check_order(
        [sell(osi("C", 105), 1, "2.00")], FLAT, max_loss_limit_usd=LIMIT, label="covered_call"
    )
    assert verdict.refusal is Refusal.NAKED_SHORT_CALL
    assert verdict.label_matches is False
    assert "judged by fill side" in verdict.detail


def test_selling_more_shares_than_held_is_short_stock_whatever_the_label() -> None:
    held = account("0", ("ALFA", 100, "100"))
    assert (
        check_order([sell("ALFA", 100, "100")], held, max_loss_limit_usd=LIMIT).structure is Structure.CLOSING
    )
    verdict = check_order([sell("ALFA", 200, "100")], held, max_loss_limit_usd=LIMIT, label="closing")
    assert verdict.refusal is Refusal.SHORT_STOCK


def test_selling_a_held_long_call_is_closing() -> None:
    held = account("0", (osi("C", 105), 1, "2.10"))
    verdict = check_order([sell(osi("C", 105), 1, "2.00")], held, max_loss_limit_usd=LIMIT, label="closing")
    assert verdict.structure is Structure.CLOSING
    assert verdict.label_matches is True
    assert verdict.max_loss_usd == Decimal("10")  # sold $0.10 under the mark


def test_selling_the_shares_under_a_covered_call_leaves_it_naked() -> None:
    held = account("0", ("ALFA", 100, "100"), (osi("C", 105), -1, "2.00"))
    verdict = check_order([sell("ALFA", 100, "100")], held, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.NAKED_SHORT_CALL


def test_short_call_against_a_held_long_call_is_a_spread() -> None:
    held = account("0", (osi("C", 100), 1, "3.00"))
    verdict = check_order([sell(osi("C", 105), 1, "1.00")], held, max_loss_limit_usd=LIMIT)
    assert verdict.structure is Structure.DEBIT_SPREAD
    assert verdict.max_loss_usd == Decimal("200")


def test_max_loss_over_limit_is_refused_and_shown() -> None:
    verdict = check_order([buy("ALFA", 300, "100")], FLAT, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.MAX_LOSS_OVER_LIMIT
    assert verdict.max_loss_usd == Decimal("30000")


@pytest.mark.parametrize(
    ("legs", "refusal"),
    [
        ([buy("ALFA", 1, "1"), buy("BRVO", 1, "1")], Refusal.MIXED_UNDERLYINGS),
        (
            [buy(osi("C", 100), 1, "3"), sell(osi("C", 105, date(2026, 3, 20)), 1, "1")],
            Refusal.MIXED_EXPIRIES,
        ),
        ([buy("ALFA", 0, "1")], Refusal.INVALID_ORDER),
        ([buy("ALFA", 1, "-1")], Refusal.INVALID_ORDER),
        ([buy("ALFA", 1, "NaN")], Refusal.INVALID_ORDER),
        ([buy("not a symbol", 1, "1")], Refusal.INVALID_ORDER),
        ([buy(osi("C", 100), 1, "3"), sell(osi("C", 100), 1, "3")], Refusal.INVALID_ORDER),
        ([buy(osi("C", 100), 1, "3"), sell(osi("P", 95), 1, "1")], Refusal.UNSUPPORTED_STRUCTURE),
    ],
)
def test_malformed_or_unsupported_orders_fail_closed(legs: list[OrderLeg], refusal: Refusal) -> None:
    assert check_order(legs, account("1000000"), max_loss_limit_usd=LIMIT).refusal is refusal
