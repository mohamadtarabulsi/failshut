"""Monthly budgets per tier, with alerts once each at 50, 75, 90 and 100 percent.

"Once" is enforced by the database, not by process memory: each alert is a row keyed
on ``(tier, month, threshold)`` and inserted with ``ON CONFLICT DO NOTHING``. Only the
insert that wins fires the alert, so restarts and concurrent workers cannot repeat
it. A new month is a new key, which is the rollover reset.

Budgets alert; they do not refuse. Refusal is the job of the daily cap and the global
spend cap.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

import structlog

from failclosed.core.db import ConnectionSource
from failclosed.core.decimal_money import to_non_negative_money
from failclosed.llm.ledger import CostLedger, month_bounds

logger = structlog.get_logger(__name__)

# Alert points as a percentage of a tier's monthly budget (illustrative, not production).
ALERT_THRESHOLDS_PCT: tuple[int, ...] = (50, 75, 90, 100)


@dataclass(frozen=True)
class BudgetAlert:
    """A tier crossed a threshold for the first time this month."""

    tier: str
    month: date
    threshold_pct: int
    spent_usd: Decimal
    budget_usd: Decimal


AlertSink = Callable[[BudgetAlert], None]


def log_alert(alert: BudgetAlert) -> None:
    """Default alert sink: one structured warning line.

    Args:
        alert: The alert.
    """
    logger.warning(
        "budget.threshold_crossed",
        tier=alert.tier,
        month=alert.month.isoformat(),
        threshold_pct=alert.threshold_pct,
        spent_usd=str(alert.spent_usd),
        budget_usd=str(alert.budget_usd),
    )


class BudgetMonitor:
    """Checks tier spend against monthly budgets after each recorded call."""

    def __init__(
        self,
        db: ConnectionSource,
        ledger: CostLedger,
        *,
        budgets_usd: Mapping[str, Decimal],
        timeout_s: float,
        sink: AlertSink = log_alert,
    ) -> None:
        """Create the monitor.

        Args:
            db: Connection source for the alert table.
            ledger: Ledger to sum spend from.
            budgets_usd: Monthly budget per tier (illustrative, not production).
            timeout_s: Statement timeout.
            sink: Receives each alert exactly once.
        """
        self._db = db
        self._ledger = ledger
        self._budgets = {tier: to_non_negative_money(v) for tier, v in budgets_usd.items()}
        self._timeout = timeout_s
        self._sink = sink

    async def check(self, tier: str, at: datetime) -> list[BudgetAlert]:
        """Fire any thresholds the tier has newly crossed this month.

        Args:
            tier: The tier that just spent.
            at: The time of the spend (selects the month).

        Returns:
            Alerts fired by this call (each threshold at most once per month).
        """
        budget = self._budgets.get(tier)
        if budget is None or budget == 0:
            return []
        spent = await self._ledger.month_total(at, tier=tier)
        crossed = [pct for pct in ALERT_THRESHOLDS_PCT if spent * 100 >= budget * pct]
        if not crossed:
            return []
        month = month_bounds(at)[0].date()
        async with self._db.acquire() as conn:
            rows = await conn.fetch(
                """
                INSERT INTO llm_budget_alerts (tier, month, threshold_pct, spent_usd, budget_usd)
                SELECT $1, $2, pct, $3, $4 FROM unnest($5::int[]) AS pct
                ON CONFLICT (tier, month, threshold_pct) DO NOTHING
                RETURNING threshold_pct
                """,
                tier,
                month,
                spent,
                budget,
                crossed,
                timeout=self._timeout,
            )
        alerts = [
            BudgetAlert(tier, month, int(row["threshold_pct"]), spent, budget)
            for row in sorted(rows, key=lambda r: int(r["threshold_pct"]))
        ]
        for alert in alerts:
            self._sink(alert)
        return alerts
