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
from failclosed.rails.bounded_loss.max_loss import Exposure, max_loss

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


# --------------------------------------------------------------------------- one semantics

MAR = date(2026, 3, 20)
TIGHT = Decimal("4000")  # below what 100 shares at $100 can lose (illustrative, not production)
SHARES = ("ALFA", 100, "100")


def test_a_loss_exactly_at_the_limit_is_allowed_and_one_cent_over_is_not() -> None:
    at = check_order([buy(osi("C", 105), 10, "1.00")], FLAT, max_loss_limit_usd=Decimal("1000"))
    assert at.allowed, at.detail
    over = check_order([buy(osi("C", 105), 10, "1.00")], FLAT, max_loss_limit_usd=Decimal("999.99"))
    assert over.refusal is Refusal.MAX_LOSS_OVER_LIMIT


def test_reported_loss_is_cents_rounded_up_but_the_limit_compares_the_exact_value() -> None:
    verdict = check_order([buy("ALFA", 1, "100.001")], FLAT, max_loss_limit_usd=Decimal("100.001"))
    assert verdict.allowed, verdict.detail
    assert verdict.max_loss_usd == Decimal("100.01")
    assert str(verdict.max_loss_usd) == "100.01"


def test_buying_is_judged_on_the_resulting_position_not_the_premium() -> None:
    held = account("0", SHARES, (osi("C", 105), 1, "2.10"))
    verdict = check_order([buy(osi("C", 105), 1, "2.00")], held, max_loss_limit_usd=LIMIT)
    assert verdict.structure is Structure.LONG_OPTION
    assert verdict.max_loss_usd == Decimal("10410.00")  # the shares, the held call and the new one


def test_an_order_that_bounds_an_unbounded_position_is_allowed_over_the_limit_if_it_fits_alone() -> None:
    naked = account("0", (osi("C", 105), -1, "2.00"))
    capped = check_order([buy(osi("C", 150), 1, "0.10")], naked, max_loss_limit_usd=TIGHT)
    assert capped.allowed, capped.detail
    assert capped.max_loss_usd == Decimal("4310.00")  # 45 wide, less the 1.90 net premium
    assert "could lose without limit" in capped.detail
    assert "this order alone can lose $10.00" in capped.detail


@pytest.mark.parametrize(
    ("held", "order"),
    [
        (("ALFA", -1, "100"), [buy("ALFA", 10_000, "100")]),  # one stray short share
        ((osi("C", 105), -1, "2.00"), [buy("ALFA", 10_000, "100")]),
        ((osi("C", 105), -1, "2.00"), [buy("ALFA", 100, "100")]),  # covers, but $10,000 alone
    ],
)
def test_an_unbounded_position_does_not_switch_the_limit_off(
    held: tuple[str, int, str], order: list[OrderLeg]
) -> None:
    verdict = check_order(order, account("0", held), max_loss_limit_usd=TIGHT)
    assert verdict.refusal is Refusal.MAX_LOSS_OVER_LIMIT, verdict.detail
    assert "this order alone can lose" in verdict.detail


def test_buying_back_a_naked_call_is_allowed_whatever_the_limit() -> None:
    held = account("0", SHARES, (osi("C", 105), -2, "2.00"))
    verdict = check_order([buy(osi("C", 105), 1, "2.00")], held, max_loss_limit_usd=TIGHT)
    assert verdict.allowed, verdict.detail
    assert verdict.structure is Structure.CLOSING
    assert verdict.max_loss_usd == Decimal("9800.00")


@pytest.mark.parametrize("symbol", ["ALFA\n", "ALFA \n", "ALFA260220C00105000\n", "\nALFA"])
def test_a_symbol_with_a_newline_is_unreadable_not_another_ticker(symbol: str) -> None:
    held = account("0", SHARES)
    bought = check_order([buy(symbol, 39, "100")], held, max_loss_limit_usd=TIGHT)
    assert bought.refusal is Refusal.INVALID_ORDER, bought.detail
    holding = account("0", (symbol, 100, "100"))
    held_verdict = check_order([buy("ALFA", 1, "100")], holding, max_loss_limit_usd=LIMIT)
    assert held_verdict.refusal is Refusal.INVALID_ORDER


def test_a_negative_zero_limit_reads_as_zero() -> None:
    verdict = check_order([buy("ALFA", 1, "100")], account("-0"), max_loss_limit_usd=Decimal("-0"))
    assert verdict.refusal is Refusal.MAX_LOSS_OVER_LIMIT
    assert "$-0" not in verdict.detail
    assert "the $0.00 limit" in verdict.detail


def test_an_order_that_leaves_the_position_unbounded_is_refused_even_if_it_helps() -> None:
    naked = account("1000000", (osi("C", 105), -2, "2.00"))
    verdict = check_order([buy(osi("C", 110), 1, "1.00")], naked, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.NAKED_SHORT_CALL
    assert verdict.max_loss_usd is None


def test_buying_back_a_covered_call_over_the_limit_adds_risk_and_is_refused() -> None:
    covered = account("0", SHARES, (osi("C", 105), -1, "2.00"))
    verdict = check_order([buy(osi("C", 105), 1, "2.00")], covered, max_loss_limit_usd=TIGHT)
    assert verdict.refusal is Refusal.MAX_LOSS_OVER_LIMIT  # the premium no longer cushions the shares
    assert verdict.max_loss_usd == Decimal("10000.00")


@pytest.mark.parametrize(
    ("limit", "acct", "legs"),
    [
        (Decimal("NaN"), FLAT, [buy("ALFA", 1, "1")]),
        (Decimal("Infinity"), FLAT, [buy("ALFA", 1, "1")]),
        (Decimal("-1"), FLAT, [buy("ALFA", 1, "1")]),
        (LIMIT, account("Infinity"), [buy("ALFA", 1, "1")]),
        (LIMIT, account("NaN"), [buy("ALFA", 1, "1")]),
        (LIMIT, account("0", ("ALFA", 100, "NaN")), [sell("ALFA", 1, "1")]),
        (LIMIT, account("0", ("ALFA", 100, "-Infinity")), [sell("ALFA", 1, "1")]),
        (LIMIT, account("0", ("ALFA", 100, "-1")), [sell("ALFA", 1, "1")]),
        (LIMIT, AccountSnapshot(Decimal(0), (Holding("ALFA", 1.5, Decimal(100)),)), [buy("ALFA", 1, "1")]),  # type: ignore[arg-type]
        (LIMIT, AccountSnapshot(Decimal(0), (Holding("ALFA", True, Decimal(100)),)), [buy("ALFA", 1, "1")]),
        (LIMIT, AccountSnapshot(Decimal(0), (Holding("ALFA", "1", Decimal(100)),)), [buy("ALFA", 1, "1")]),  # type: ignore[arg-type]
        (LIMIT, AccountSnapshot(Decimal(0), (Holding(7, 1, Decimal(100)),)), [buy("ALFA", 1, "1")]),  # type: ignore[arg-type]
        (LIMIT, account("0", ("not a symbol", 1, "1")), [buy("ALFA", 1, "1")]),
        (LIMIT, FLAT, [OrderLeg("ALFA", "short", 1, Decimal(1))]),  # type: ignore[arg-type]
        (LIMIT, FLAT, [buy("ALFA", 1, "1E+60")]),
        (LIMIT, FLAT, [buy("ALFA", 1, "1." + "1" * 60)]),
    ],
)
def test_unreadable_inputs_are_refused_never_raised(
    limit: Decimal, acct: AccountSnapshot, legs: list[OrderLeg]
) -> None:
    verdict = check_order(legs, acct, max_loss_limit_usd=limit)
    assert not verdict.allowed
    assert verdict.refusal is Refusal.INVALID_ORDER
    assert verdict.max_loss_usd is None


# --------------------------------------------------------------------------- expiries and underlyings


def test_a_calendar_is_refused_whichever_way_round() -> None:
    calendar = [sell(osi("C", 105), 1, "1.00"), buy(osi("C", 105, MAR), 1, "2.00")]
    verdict = check_order(calendar, account("1000000"), max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.MIXED_EXPIRIES


def test_buying_options_on_two_expiries_is_allowed_at_their_premium() -> None:
    legs = [buy(osi("C", 105), 1, "1.00"), buy(osi("P", 95, MAR), 2, "3.00")]
    verdict = check_order(legs, FLAT, max_loss_limit_usd=LIMIT)
    assert verdict.structure is Structure.LONG_OPTION
    assert verdict.max_loss_usd == Decimal("700.00")


def test_a_long_option_on_another_expiry_counts_as_worthless() -> None:
    held = account("0", SHARES, (osi("P", 95, MAR), 1, "3.00"))
    covered_call = [sell(osi("C", 105), 1, "2.00")]
    verdict = check_order(covered_call, held, max_loss_limit_usd=LIMIT)
    assert verdict.structure is Structure.COVERED_CALL
    assert verdict.max_loss_usd == Decimal("10100.00")  # the March put protects nothing in February
    tight = check_order(covered_call, held, max_loss_limit_usd=TIGHT)
    assert tight.refusal is Refusal.MAX_LOSS_OVER_LIMIT, "no before/after comparison across expiries"
    assert "more than one expiry" in tight.detail


def test_shorts_on_two_expiries_are_refused() -> None:
    held = account("1000000", SHARES, (osi("P", 90, MAR), -1, "2.00"))
    verdict = check_order([sell(osi("C", 105), 1, "2.00")], held, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.MIXED_EXPIRIES


def test_closing_across_expiries_is_judged_on_what_is_left() -> None:
    two_naked = account("0", (osi("C", 105), -1, "2.00"), (osi("C", 105, MAR), -1, "3.00"))
    both = [buy(osi("C", 105), 1, "2.00"), buy(osi("C", 105, MAR), 1, "3.00")]
    verdict = check_order(both, two_naked, max_loss_limit_usd=TIGHT)
    assert verdict.structure is Structure.CLOSING
    assert verdict.max_loss_usd == Decimal("0.00")
    two_puts = account("1000000", (osi("P", 90), -1, "2.00"), (osi("P", 90, MAR), -1, "3.00"))
    one = check_order([buy(osi("P", 90, MAR), 1, "3.00")], two_puts, max_loss_limit_usd=LIMIT)
    assert one.structure is Structure.CLOSING
    assert one.max_loss_usd == Decimal("8800.00")  # the February put left behind


def test_holdings_on_other_underlyings_do_not_count_toward_the_loss() -> None:
    other = account("0", ("BRVO", 1000, "45"), (osi("C", 50, root="BRVO"), -3, "1.00"))
    verdict = check_order([buy("ALFA", 10, "100")], other, max_loss_limit_usd=LIMIT)
    assert verdict.structure is Structure.LONG_STOCK
    assert verdict.max_loss_usd == Decimal("1000.00")


def test_cash_behind_short_puts_is_counted_across_underlyings() -> None:
    put = [sell(osi("P", 50), 1, "1.20")]
    assert check_order(put, account("5000"), max_loss_limit_usd=LIMIT).allowed
    pledged = account("5000", (osi("P", 40, root="BRVO"), -1, "1.00"))
    verdict = check_order(put, pledged, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.NAKED_SHORT_PUT
    assert "$9000.00" in verdict.detail


def test_an_order_that_needs_no_more_put_cash_is_not_refused_for_it() -> None:
    short_of_cash = account("5000", SHARES, (osi("P", 50), -2, "1.00"))
    covered_call = check_order([sell(osi("C", 105), 1, "2.00")], short_of_cash, max_loss_limit_usd=LIMIT)
    assert covered_call.structure is Structure.COVERED_CALL
    another_put = check_order([sell(osi("P", 45), 1, "1.00")], short_of_cash, max_loss_limit_usd=LIMIT)
    assert another_put.refusal is Refusal.NAKED_SHORT_PUT


def test_an_order_that_sells_a_put_needs_the_cash_even_if_the_measure_falls() -> None:
    # A long 5 put "covers" the short 95 put in the cash measure whatever the strikes, so the
    # measure falls from $10,000 to $9,500 while the real cash needed rises by about $9,000.
    short_put = account("0", (osi("P", 100), -1, "5.00"))
    order = [buy(osi("P", 5), 1, "0.05"), sell(osi("P", 95), 1, "3.00")]
    verdict = check_order(order, short_put, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.NAKED_SHORT_PUT, verdict.detail


def test_a_long_put_on_another_underlying_does_not_secure_a_short_put() -> None:
    held = account("0", (osi("P", 40, root="BRVO"), 1, "1.00"))
    verdict = check_order([sell(osi("P", 50), 1, "1.20")], held, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.NAKED_SHORT_PUT
    assert "$5000.00" in verdict.detail


def test_the_position_is_valued_at_the_short_expiry_not_the_earliest() -> None:
    # Shares, a short March call and a new February put: March is the horizon, and the
    # February put, held net long on another expiry, is written off at its price.
    held = account("0", SHARES, (osi("C", 105, MAR), -1, "3.00"))
    verdict = check_order([buy(osi("P", 95), 1, "2.00")], held, max_loss_limit_usd=LIMIT)
    assert verdict.allowed, verdict.detail
    assert verdict.structure is Structure.LONG_OPTION
    assert verdict.max_loss_usd == Decimal("9900.00")


def test_stock_and_options_bought_together_are_not_on_the_allow_list() -> None:
    married_put = [buy("ALFA", 100, "100"), buy(osi("P", 95), 1, "2.00")]
    verdict = check_order(married_put, FLAT, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.UNSUPPORTED_STRUCTURE
    assert verdict.max_loss_usd == Decimal("700.00")


def test_a_long_put_on_another_expiry_does_not_secure_a_short_put() -> None:
    held = account("0", (osi("P", 50, MAR), 1, "1.50"))
    verdict = check_order([sell(osi("P", 50), 1, "1.20")], held, max_loss_limit_usd=LIMIT)
    assert verdict.refusal is Refusal.NAKED_SHORT_PUT


def test_going_past_flat_is_not_closing_whatever_the_label() -> None:
    held = account("0", SHARES, (osi("C", 105), 1, "2.00"))
    verdict = check_order([sell(osi("C", 105), 2, "2.00")], held, max_loss_limit_usd=LIMIT, label="closing")
    assert verdict.allowed, verdict.detail  # the shares cover the one call left short
    assert verdict.structure is not Structure.CLOSING
    assert verdict.label_matches is False


def test_with_no_short_options_the_earliest_expiry_is_valued_and_later_ones_written_off() -> None:
    held = account("0", SHARES, (osi("P", 95), 1, "2.00"), (osi("P", 90, MAR), 1, "3.00"))
    verdict = check_order([buy("ALFA", 10, "100")], held, max_loss_limit_usd=LIMIT)
    # 110 shares to zero, the February put pays 9,500, both puts' marks are spent.
    assert verdict.max_loss_usd == Decimal("2000.00")


def test_only_options_held_net_long_can_be_written_off() -> None:
    short_put = Exposure(OptionContract("ALFA", MAR, Right.PUT, Decimal(90)), -1, Decimal(3))
    with pytest.raises(ValueError, match="net long"):
        max_loss([], written_off=[short_put])
    with pytest.raises(ValueError, match="net long"):
        max_loss([], written_off=[Exposure("ALFA", 1, Decimal(100))])
    # Net long one put: paid 400 for two, received 300 for one, so 100 is lost if it expires worthless.
    net_long = [short_put, Exposure(short_put.instrument, 2, Decimal(2))]
    assert max_loss([], written_off=net_long) == Decimal(100)
