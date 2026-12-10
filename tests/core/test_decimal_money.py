"""Money is Decimal end to end; non-finite values are refused from every input type."""

from decimal import Decimal

import pytest

from failclosed.core.decimal_money import (
    MoneyParseError,
    NonFiniteMoneyError,
    micros_to_usd,
    to_money,
    to_non_negative_money,
    usd_to_micros,
)


@pytest.mark.parametrize(
    "value",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        "NaN",
        "sNaN",
        "Infinity",
        "-inf",
        Decimal("NaN"),
        Decimal("-Infinity"),
    ],
)
def test_non_finite_is_refused_from_float_str_and_decimal(value: object) -> None:
    with pytest.raises(NonFiniteMoneyError):
        to_money(value)  # type: ignore[arg-type]


def test_float_goes_through_repr_not_binary_expansion() -> None:
    assert to_money(0.1) == Decimal("0.1")
    assert to_money(0.1) + to_money(0.2) == Decimal("0.3")


@pytest.mark.parametrize("value", [True, False, "", "  ", "12abc", "1" * 65, None, [1]])
def test_garbage_is_refused(value: object) -> None:
    with pytest.raises(MoneyParseError):
        to_money(value)  # type: ignore[arg-type]


def test_negative_refused_where_spend_cannot_be_negative() -> None:
    assert to_non_negative_money("0") == Decimal(0)
    with pytest.raises(MoneyParseError):
        to_non_negative_money("-0.01")


def test_micro_dollars_round_up_so_reservations_never_undercount() -> None:
    assert usd_to_micros(Decimal("0.0000001")) == 1
    assert usd_to_micros(Decimal("1.25")) == 1_250_000
    assert micros_to_usd(1_250_000) == Decimal("1.25")
    assert micros_to_usd(usd_to_micros(Decimal("3.000001"))) == Decimal("3.000001")
