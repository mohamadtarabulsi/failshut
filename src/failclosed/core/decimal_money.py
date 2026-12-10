"""Decimal money: exact, finite, and never computed through float arithmetic.

Every amount that can become a dollar figure enters the system through
:func:`to_money`. It accepts ``Decimal``, ``int``, ``str`` and (reluctantly) ``float``,
and refuses NaN and infinity from every one of them. A float is converted through its
shortest ``repr`` so ``0.1`` becomes ``Decimal("0.1")`` rather than the binary
expansion; after that boundary nothing touches float again.

Redis counters store integer micro-dollars. :func:`usd_to_micros` rounds *up* so a
counter can over-state spend by at most one micro-dollar per call, never under-state it.
"""

from __future__ import annotations

import math
from decimal import ROUND_CEILING, Decimal, InvalidOperation

MICROS_PER_USD = 1_000_000
_MAX_TEXT_LEN = 64


class MoneyError(ValueError):
    """Base class for values that cannot be money."""


class NonFiniteMoneyError(MoneyError):
    """NaN or infinity reached a money boundary."""


class MoneyParseError(MoneyError):
    """A value has a type or text that is not a parseable amount."""


def to_money(value: Decimal | int | float | str) -> Decimal:
    """Convert a value to a finite ``Decimal``.

    Args:
        value: The amount. ``bool`` is refused even though it is an ``int``.

    Returns:
        The amount as a finite ``Decimal``.

    Raises:
        NonFiniteMoneyError: If the value is NaN, sNaN or +/- infinity.
        MoneyParseError: If the value has an unsupported type or unparseable text.
    """
    if isinstance(value, bool):
        raise MoneyParseError("bool is not an amount")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise NonFiniteMoneyError(f"non-finite float amount: {value!r}")
        result = Decimal(repr(value))
    elif isinstance(value, str):
        result = _parse_text(value)
    else:
        raise MoneyParseError(f"unsupported amount type: {type(value).__name__}")
    if not result.is_finite():
        raise NonFiniteMoneyError(f"non-finite amount: {result!r}")
    return result


def _parse_text(text: str) -> Decimal:
    stripped = text.strip()
    if not stripped or len(stripped) > _MAX_TEXT_LEN:
        raise MoneyParseError("amount text is empty or too long")
    try:
        return Decimal(stripped)
    except InvalidOperation as exc:
        raise MoneyParseError(f"unparseable amount: {stripped!r}") from exc


def to_non_negative_money(value: Decimal | int | float | str) -> Decimal:
    """Convert a value with :func:`to_money` and refuse negative amounts.

    Args:
        value: The amount.

    Returns:
        The finite, non-negative amount.

    Raises:
        MoneyError: If the value is not money or is negative.
    """
    result = to_money(value)
    if result < 0:
        raise MoneyParseError(f"amount must not be negative: {result}")
    return result


def usd_to_micros(amount: Decimal) -> int:
    """Convert dollars to integer micro-dollars, rounding up.

    Args:
        amount: A finite, non-negative dollar amount.

    Returns:
        The amount in micro-dollars, rounded toward positive infinity.

    Raises:
        MoneyError: If the amount is non-finite or negative.
    """
    checked = to_non_negative_money(amount)
    return int((checked * MICROS_PER_USD).to_integral_value(rounding=ROUND_CEILING))


def micros_to_usd(micros: int) -> Decimal:
    """Convert integer micro-dollars back to an exact dollar ``Decimal``.

    Args:
        micros: The amount in micro-dollars.

    Returns:
        The dollar amount, exact.
    """
    return Decimal(micros).scaleb(-6)
