"""Tool arguments: strict, closed-set, and refused whole on any unknown field.

Symbols must be in the market's closed universe (passed as validation context), sides
and labels come from fixed enums, quantities are strict integers and prices are decimal
strings (never JSON floats).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, ValidationInfo, field_validator

from failclosed.mcp.market import MarketData
from failclosed.rails.bounded_loss import Structure
from failclosed.rails.bounded_loss.validator import MAX_LEGS, MAX_QUANTITY

UNIVERSE_CONTEXT_KEY = "market"

Symbol = Annotated[str, Field(min_length=1, max_length=21)]


def _known(symbol: str, info: ValidationInfo) -> str:
    market: MarketData | None = (info.context or {}).get(UNIVERSE_CONTEXT_KEY)
    if market is None or not market.is_known(symbol):
        raise ValueError("symbol is not in the served universe")
    return symbol


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GetQuoteParams(_Params):
    """Arguments for ``get_quote``."""

    symbol: Symbol = Field(description="A served ticker or OSI option symbol")

    _symbol_known = field_validator("symbol")(_known)


class ListPositionsParams(_Params):
    """``list_positions`` takes no arguments: the tenant comes from the token."""


class LegParams(_Params):
    """One order leg."""

    symbol: Symbol = Field(description="A served ticker or OSI option symbol")
    side: Literal["buy", "sell"]
    quantity: StrictInt = Field(ge=1, le=MAX_QUANTITY, description="Shares, or option contracts")
    limit_price: str = Field(pattern=r"^\d{1,7}(\.\d{1,4})?$", description="Decimal string, e.g. '1.25'")

    _symbol_known = field_validator("symbol")(_known)


class CheckMaxLossParams(_Params):
    """Arguments for ``check_max_loss``."""

    legs: list[LegParams] = Field(min_length=1, max_length=MAX_LEGS)
    label: Structure | None = Field(
        default=None, description="What the caller calls the trade. Reported, never trusted."
    )


def argument_refusal(error: ValidationError) -> str:
    """Summarise a validation error without echoing the caller's values or key names.

    The location of an error is made of declared field names and list indexes, except for
    an unknown argument, whose name the caller chose: that name is dropped, so a refusal
    cannot carry text written by the model back to the model.

    Args:
        error: The pydantic error.

    Returns:
        A short, value-free description.
    """
    parts = []
    for item in error.errors(include_input=False, include_url=False)[:5]:
        loc = item["loc"][:-1] if item["type"] == "extra_forbidden" else item["loc"]
        where = ".".join(str(p) for p in loc) or "arguments"
        message = "unknown argument (not accepted)" if item["type"] == "extra_forbidden" else item["msg"]
        parts.append(f"{where}: {message}")
    return "; ".join(parts)
