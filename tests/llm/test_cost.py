"""Exact Decimal pricing, an idempotent ledger, and budget alerts that fire once per month."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from failclosed.core.db import SingleConnectionSource
from failclosed.llm.budgets import BudgetAlert, BudgetMonitor
from failclosed.llm.ledger import CostLedger, LedgerEntry, month_bounds
from failclosed.llm.pricing import ModelPrice, cost_usd, worst_case_cost_usd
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
