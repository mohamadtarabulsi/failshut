"""Decimal prices per model and exact cost arithmetic.

Prices are dollars per million tokens. Every routable model must carry a price (see
:class:`failclosed.llm.router.ModelSpec`): a model whose worst-case cost cannot be
bounded is never called.

Some models charge more for long prompts. A :class:`ModelPrice` may carry a
:class:`LongContextPrice`: once a call's prompt (input, cache-read and cache-write tokens
together) exceeds its threshold, the long-context rates apply to every token of that
call, output included. Long-context rates may not be lower than the base rates, so the
worst-case bound can always take the dearer card without under-counting.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from failclosed.core.decimal_money import to_non_negative_money
from failclosed.llm.types import Usage

_PER_MILLION = Decimal(1_000_000)
_MAX_PRICE_PLACES = 6
_RATES = ("input_per_mtok", "output_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok")


class _Rates(BaseModel):
    """USD per million tokens, by token kind."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cache_read_per_mtok: Decimal
    cache_write_per_mtok: Decimal

    @field_validator(*_RATES, mode="before")
    @classmethod
    def _finite_non_negative(cls, value: Decimal | int | str) -> Decimal:
        price = to_non_negative_money(value)
        exponent = price.as_tuple().exponent
        if isinstance(exponent, int) and -exponent > _MAX_PRICE_PLACES:
            raise ValueError(f"prices carry at most {_MAX_PRICE_PLACES} decimal places")
        return price


class LongContextPrice(_Rates):
    """Rates for a call whose prompt is longer than ``above_input_tokens``.

    The prompt counts input, cache-read and cache-write tokens together. Above the
    threshold these rates apply to the whole call, output included. The threshold must be
    a positive ``int``: text, floats and booleans are refused rather than converted.
    """

    above_input_tokens: int = Field(gt=0, strict=True)


class ModelPrice(_Rates):
    """USD per million tokens, by token kind, with optional long-context rates."""

    long_context: LongContextPrice | None = None

    @model_validator(mode="after")
    def _long_context_costs_at_least_as_much(self) -> ModelPrice:
        if self.long_context is not None:
            cheaper = [rate for rate in _RATES if getattr(self.long_context, rate) < getattr(self, rate)]
            if cheaper:
                raise ValueError(f"long-context rates are below the base rates: {cheaper}")
        return self


def _rates_for(price: ModelPrice, prompt_tokens: int) -> _Rates:
    long_rates = price.long_context
    if long_rates is not None and prompt_tokens > long_rates.above_input_tokens:
        return long_rates
    return price


def cost_usd(price: ModelPrice, usage: Usage) -> Decimal:
    """Exact cost of one call.

    Args:
        price: The model's prices.
        usage: Reported token counts. Input, cache-read and cache-write tokens together
            choose between the base and the long-context rates.

    Returns:
        Cost in USD, exact (no rounding).
    """
    prompt = usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
    rates = _rates_for(price, prompt)
    total = (
        rates.input_per_mtok * usage.input_tokens
        + rates.output_per_mtok * usage.output_tokens
        + rates.cache_read_per_mtok * usage.cache_read_tokens
        + rates.cache_write_per_mtok * usage.cache_write_tokens
    )
    return total / _PER_MILLION


def worst_case_cost_usd(price: ModelPrice, *, input_tokens: int, max_output_tokens: int) -> Decimal:
    """Upper bound on a call's cost before it is made.

    Every input token is priced at the dearest of the plain, cache-read and cache-write
    rates, and the output is assumed to run to ``max_output_tokens``. When ``input_tokens`` is above
    the long-context threshold the long-context rates are used, which are never lower;
    at or below it the prompt cannot cross the threshold, because ``input_tokens``
    bounds every prompt token, cached or not.

    Args:
        price: The model's prices.
        input_tokens: Estimated input tokens (overestimate, never under), counting
            cache-read and cache-write tokens too.
        max_output_tokens: The request's output ceiling.

    Returns:
        The bound in USD.
    """
    rates = _rates_for(price, input_tokens)
    input_rate = max(rates.input_per_mtok, rates.cache_read_per_mtok, rates.cache_write_per_mtok)
    return (input_rate * input_tokens + rates.output_per_mtok * max_output_tokens) / _PER_MILLION
