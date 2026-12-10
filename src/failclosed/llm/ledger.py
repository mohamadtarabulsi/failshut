"""The durable cost ledger: one row per billable attempt, idempotent.

The ledger is the source of truth for spend. Redis counters are fast estimates
that can be lost; the ledger is what the global spend cap sums. A row's key is the
request id plus the provider and model tried, and ``record`` uses ``ON CONFLICT DO
NOTHING`` on it, so a retried write, a replayed queue message or a duplicate delivery
is counted exactly once, while a request that falls back across models records each
attempt that may have been billed.

An attempt whose billing is unknown (it timed out, was cancelled, or the provider broke
its contract) is recorded at its reserved worst-case cost with ``estimated`` set, so the
monthly total can over-count but never under-count.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from failclosed.core.db import ConnectionSource
from failclosed.core.decimal_money import to_non_negative_money
from failclosed.llm.types import Usage


@dataclass(frozen=True)
class LedgerEntry:
    """One priced attempt. ``estimated`` marks a worst-case cost for unknown billing."""

    request_id: str
    provider: str
    model: str
    tier: str
    usage: Usage
    cost_usd: Decimal
    occurred_at: datetime
    estimated: bool = False


def month_bounds(at: datetime) -> tuple[datetime, datetime]:
    """Return ``[start, end)`` of the UTC calendar month containing ``at``.

    Args:
        at: A timezone-aware time.

    Returns:
        Month start and next month start, both UTC.
    """
    utc = at.astimezone(UTC)
    start = datetime(utc.year, utc.month, 1, tzinfo=UTC)
    end = datetime(utc.year + (utc.month == 12), utc.month % 12 + 1, 1, tzinfo=UTC)
    return start, end


class CostLedger:
    """Reads and writes ``llm_cost_ledger``."""

    def __init__(self, db: ConnectionSource, *, timeout_s: float) -> None:
        """Create the ledger.

        Args:
            db: Connection source.
            timeout_s: Statement timeout.
        """
        self._db = db
        self._timeout = timeout_s

    async def record(self, entry: LedgerEntry) -> bool:
        """Insert one row; a duplicate (request id, provider, model) is ignored.

        Args:
            entry: The priced attempt.

        Returns:
            ``True`` if a new row was written, ``False`` for a duplicate.
        """
        cost = to_non_negative_money(entry.cost_usd)
        async with self._db.acquire() as conn:
            inserted = await conn.fetchval(
                """
                INSERT INTO llm_cost_ledger
                    (request_id, provider, model, tier, input_tokens, output_tokens,
                     cache_read_tokens, cache_write_tokens, cost_usd, estimated, occurred_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                ON CONFLICT (request_id, provider, model) DO NOTHING
                RETURNING true
                """,
                entry.request_id,
                entry.provider,
                entry.model,
                entry.tier,
                entry.usage.input_tokens,
                entry.usage.output_tokens,
                entry.usage.cache_read_tokens,
                entry.usage.cache_write_tokens,
                cost,
                entry.estimated,
                entry.occurred_at,
                timeout=self._timeout,
            )
        return bool(inserted)

    async def month_total(self, at: datetime, *, tier: str | None = None) -> Decimal:
        """Sum spend for the UTC month containing ``at``.

        Args:
            at: Any time in the month.
            tier: Restrict to one tier, or ``None`` for all.

        Returns:
            Exact total in USD.
        """
        start, end = month_bounds(at)
        async with self._db.acquire() as conn:
            total = await conn.fetchval(
                """
                SELECT COALESCE(SUM(cost_usd), 0) FROM llm_cost_ledger
                WHERE occurred_at >= $1 AND occurred_at < $2 AND ($3::text IS NULL OR tier = $3)
                """,
                start,
                end,
                tier,
                timeout=self._timeout,
            )
        return to_non_negative_money(Decimal(str(total)))
