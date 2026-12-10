"""Decimal prices per model and exact cost arithmetic.

Prices are dollars per million tokens. Every routable model must carry a price (see
:class:`failclosed.llm.router.ModelSpec`): a model whose worst-case cost cannot be
bounded is never called.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, field_validator

from failclosed.core.decimal_money import to_non_negative_money
from failclosed.llm.types import Usage

_PER_MILLION = Decimal(1_000_000)
_MAX_PRICE_PLACES = 6


class ModelPrice(BaseModel):
    """USD per million tokens, by token kind."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cache_read_per_mtok: Decimal
    cache_write_per_mtok: Decimal

    @field_validator("*", mode="before")
    @classmethod
    def _finite_non_negative(cls, value: Decimal | int | str) -> Decimal:
        price = to_non_negative_money(value)
        exponent = price.as_tuple().exponent
        if isinstance(exponent, int) and -exponent > _MAX_PRICE_PLACES:
            raise ValueError(f"prices carry at most {_MAX_PRICE_PLACES} decimal places")
        return price


def cost_usd(price: ModelPrice, usage: Usage) -> Decimal:
    """Exact cost of one call.

    Args:
        price: The model's prices.
        usage: Reported token counts.

    Returns:
        Cost in USD, exact (no rounding).
    """
    total = (
        price.input_per_mtok * usage.input_tokens
        + price.output_per_mtok * usage.output_tokens
        + price.cache_read_per_mtok * usage.cache_read_tokens
        + price.cache_write_per_mtok * usage.cache_write_tokens
    )
    return total / _PER_MILLION


def worst_case_cost_usd(price: ModelPrice, *, input_tokens: int, max_output_tokens: int) -> Decimal:
    """Upper bound on a call's cost before it is made.

    Every input token is priced at the dearer of the plain and cache-write rates, and
    the output is assumed to run to ``max_output_tokens``.

    Args:
        price: The model's prices.
        input_tokens: Estimated input tokens (overestimate, never under).
        max_output_tokens: The request's output ceiling.

    Returns:
        The bound in USD.
    """
    input_rate = max(price.input_per_mtok, price.cache_write_per_mtok)
    return (input_rate * input_tokens + price.output_per_mtok * max_output_tokens) / _PER_MILLION
