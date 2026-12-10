"""Exact Decimal pricing, an idempotent ledger, and budget alerts that fire once per month."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from failclosed.core.db import SingleConnectionSource
from failclosed.llm.budgets import BudgetAlert, BudgetMonitor
from failclosed.llm.ledger import CostLedger, LedgerEntry, month_bounds
from failclosed.llm.pricing import LongContextPrice, ModelPrice, cost_usd, worst_case_cost_usd
from failclosed.llm.types import Usage

PRICE = ModelPrice(
    input_per_mtok=Decimal("3.00"),
    output_per_mtok=Decimal("15.00"),
    cache_read_per_mtok=Decimal("0.30"),
    cache_write_per_mtok=Decimal("3.75"),
)
JAN = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


def entry(request_id: str, cost: str, *, tier: str = "standard", at: datetime = JAN) -> LedgerEntry:
    return LedgerEntry(
        request_id=request_id,
        provider="fake",
        model="model-a",
        tier=tier,
        usage=Usage(input_tokens=10, output_tokens=10),
        cost_usd=Decimal(cost),
        occurred_at=at,
    )


def test_cost_is_exact_decimal() -> None:
    usage = Usage(input_tokens=1234, output_tokens=567, cache_read_tokens=8901, cache_write_tokens=23)
    # 3*1234 + 15*567 + 0.30*8901 + 3.75*23 = 3702 + 8505 + 2670.30 + 86.25 = 14963.55 per million
    assert cost_usd(PRICE, usage) == Decimal("0.01496355")
    total = sum(
        (cost_usd(PRICE, Usage(input_tokens=1, output_tokens=0)) for _ in range(1_000_000)), Decimal(0)
    )
    assert total == Decimal("3.00")


def test_worst_case_prices_input_at_the_dearer_rate_and_full_output() -> None:
    assert worst_case_cost_usd(PRICE, input_tokens=1000, max_output_tokens=100) == Decimal("0.00525")


@pytest.mark.parametrize("bad", ["NaN", "-1", "0.0000001", float("inf")])
def test_prices_must_be_finite_non_negative_and_at_most_six_places(bad: object) -> None:
    with pytest.raises(ValidationError):
        ModelPrice(input_per_mtok=bad, output_per_mtok=1, cache_read_per_mtok=1, cache_write_per_mtok=1)  # type: ignore[arg-type]


# Illustrative rates, not any provider's: above 1,000 prompt tokens every rate is dearer.
LONG = LongContextPrice(
    above_input_tokens=1000,
    input_per_mtok=Decimal("4"),
    output_per_mtok=Decimal("15"),
    cache_read_per_mtok=Decimal("0.4"),
    cache_write_per_mtok=Decimal("5"),
)
TIERED = ModelPrice(
    input_per_mtok=Decimal("2"),
    output_per_mtok=Decimal("10"),
    cache_read_per_mtok=Decimal("0.2"),
    cache_write_per_mtok=Decimal("2.5"),
    long_context=LONG,
)


def test_long_context_rates_apply_to_the_whole_call_above_the_threshold() -> None:
    # At the threshold: base rates. 2*1000 + 10*100 = 3000 per million.
    assert cost_usd(TIERED, Usage(input_tokens=1000, output_tokens=100)) == Decimal("0.003")
    # One token over: long-context rates for every token. 4*1001 + 15*100 = 5504 per million.
    assert cost_usd(TIERED, Usage(input_tokens=1001, output_tokens=100)) == Decimal("0.005504")


def test_cached_prompt_tokens_count_toward_the_long_context_threshold() -> None:
    usage = Usage(input_tokens=400, output_tokens=100, cache_read_tokens=500, cache_write_tokens=101)
    # 1001 prompt tokens: 4*400 + 15*100 + 0.4*500 + 5*101 = 3805 per million.
    assert cost_usd(TIERED, usage) == Decimal("0.003805")


def test_worst_case_uses_the_long_context_card_when_the_input_bound_exceeds_the_threshold() -> None:
    # Dearest input rate times the bound, plus the full output: 2.5*1000 + 10*100 = 3500.
    assert worst_case_cost_usd(TIERED, input_tokens=1000, max_output_tokens=100) == Decimal("0.0035")
    # 5*1001 + 15*100 = 6505.
    assert worst_case_cost_usd(TIERED, input_tokens=1001, max_output_tokens=100) == Decimal("0.006505")


@pytest.mark.parametrize("bound", [1, 999, 1000, 1001, 1500])
def test_worst_case_never_under_counts_any_usage_within_its_bounds(bound: int) -> None:
    worst = worst_case_cost_usd(TIERED, input_tokens=bound, max_output_tokens=100)
    for cached in (0, bound // 2, bound):
        for kind in ("cache_read_tokens", "cache_write_tokens"):
            usage = Usage(input_tokens=bound - cached, output_tokens=100, **{kind: cached})
            assert cost_usd(TIERED, usage) <= worst


def test_worst_case_prices_input_at_a_dear_cache_read_rate_too() -> None:
    odd = ModelPrice(input_per_mtok=1, output_per_mtok=1, cache_read_per_mtok=9, cache_write_per_mtok=2)
    assert worst_case_cost_usd(odd, input_tokens=1000, max_output_tokens=0) == Decimal("0.009")
    assert cost_usd(odd, Usage(input_tokens=0, output_tokens=0, cache_read_tokens=1000)) == Decimal("0.009")


@pytest.mark.parametrize(
    "rate", ["input_per_mtok", "output_per_mtok", "cache_read_per_mtok", "cache_write_per_mtok"]
)
def test_long_context_rates_below_the_base_rates_are_refused(rate: str) -> None:
    cheaper = LONG.model_copy(update={rate: Decimal("0.1")})
    with pytest.raises(ValidationError, match="below the base rates"):
        TIERED.model_validate({**TIERED.model_dump(), "long_context": cheaper.model_dump()})


@pytest.mark.parametrize(
    "change",
    [
        {"above_input_tokens": 0},
        {"above_input_tokens": True},  # a bool is not a token count
        {"above_input_tokens": "1000"},
        {"above_input_tokens": 1000.5},
        {"input_per_mtok": "NaN"},
        {"output_per_mtok": "0.0000001"},
    ],
    ids=["zero-threshold", "bool-threshold", "text-threshold", "fraction-threshold", "nan-rate", "sub-micro"],
)
def test_long_context_threshold_and_rates_are_validated(change: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        LongContextPrice.model_validate({**LONG.model_dump(), **change})


def test_month_bounds_roll_over_the_year() -> None:
    assert month_bounds(datetime(2026, 12, 31, 23, 59, tzinfo=UTC)) == (
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
    )


async def test_ledger_counts_a_duplicate_request_once(db: SingleConnectionSource) -> None:
    ledger = CostLedger(db, timeout_s=5)
    assert await ledger.record(entry("req-00000001", "1.10"))
    assert not await ledger.record(entry("req-00000001", "1.10"))
    assert await ledger.record(entry("req-00000002", "2.20", tier="premium"))
    assert await ledger.month_total(JAN) == Decimal("3.30")
    assert await ledger.month_total(JAN, tier="premium") == Decimal("2.20")


async def test_each_budget_alert_fires_once_and_rolls_over_monthly(db: SingleConnectionSource) -> None:
    ledger = CostLedger(db, timeout_s=5)
    fired: list[BudgetAlert] = []
    monitor = BudgetMonitor(
        db, ledger, budgets_usd={"standard": Decimal("100")}, timeout_s=5, sink=fired.append
    )

    async def spend(request_id: str, cost: str, at: datetime = JAN) -> list[int]:
        await ledger.record(entry(request_id, cost, at=at))
        return [a.threshold_pct for a in await monitor.check("standard", at)]

    assert await spend("req-jan-0001", "49.99") == []
    assert await spend("req-jan-0002", "0.01") == [50]
    assert await spend("req-jan-0003", "1") == []
    assert await spend("req-jan-0004", "40") == [75, 90]
    assert await spend("req-jan-0005", "20") == [100]
    assert await spend("req-jan-0006", "20") == []
    assert [a.threshold_pct for a in fired] == [50, 75, 90, 100]

    feb = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    assert await spend("req-feb-0001", "50", at=feb) == [50]
    assert fired[-1].month.isoformat() == "2026-02-01"
