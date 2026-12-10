"""The durable cost ledger: a row for every attempt, written before money can move.

The ledger is the source of truth for spend. Redis counters are fast estimates that can
be lost; the ledger is what the monthly cap and the budgets read, and what a lost daily
counter is rebuilt from.

Each attempt to call a model goes through these states:

``reserved``
    Written by :meth:`CostLedger.reserve` before the provider is called, at the
    attempt's worst-case cost, in the same locked transaction that checks the monthly
    cap. If the row cannot be written, the call is not made.
``billed``
    The provider reported usage; the cost is the exact price of that usage.
``estimated``
    Billing is unknown (a timeout, a cancellation, a reply that broke the provider's
    contract); the cost stays at the worst case.
``released``
    The provider certainly did not bill; the cost is zero.

A row left ``reserved`` (its process died mid-call) keeps counting at its worst case.
So the ledger can over-count, never under-count.

The key is (request id, provider, model). ``call_id`` ties together the attempts of one
gateway call, so a request id that a later call reuses is refused before any provider is
called: one request id, one billable request. Only an attempt that was released (certainly
not billed) can be reserved again under the same key.

Monthly totals live in ``llm_spend_months``, kept by a trigger on every ledger write.
Reservations lock the month's row, which serialises them: the cap check and the insert
are one step, so concurrent callers cannot overshoot the cap together.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from failclosed.core.db import ConnectionSource
from failclosed.core.decimal_money import MICROS_PER_USD, to_non_negative_money
from failclosed.llm.errors import DuplicateRequestError, MonthlyCapReachedError, SpendCapEngagedError
from failclosed.llm.types import Usage


class LedgerState(StrEnum):
    """Where an attempt's billing stands."""

    RESERVED = "reserved"
    BILLED = "billed"
    ESTIMATED = "estimated"
    RELEASED = "released"


@dataclass(frozen=True)
class LedgerEntry:
    """One priced attempt."""

    request_id: str
    provider: str
    model: str
    tier: str
    usage: Usage
    cost_usd: Decimal
    occurred_at: datetime
    state: LedgerState = LedgerState.BILLED
    call_id: uuid.UUID | None = None


def attempt_key(call_id: uuid.UUID, model: str) -> str:
    """Name one attempt of a gateway call: its call id and its model.

    Args:
        call_id: The gateway call.
        model: The model the attempt asks.

    Returns:
        The key, as :attr:`LedgerHold.attempt` and :attr:`DayPosition.in_flight` give it.
    """
    return f"{call_id}:{model}"


@dataclass(frozen=True)
class LedgerHold:
    """A ``reserved`` row: the handle the gateway settles, estimates or releases."""

    request_id: str
    provider: str
    model: str
    call_id: uuid.UUID
    worst_case_usd: Decimal
    occurred_at: datetime

    @property
    def attempt(self) -> str:
        """The attempt's key (see :func:`attempt_key`)."""
        return attempt_key(self.call_id, self.model)


@dataclass(frozen=True)
class MonthPosition:
    """A UTC month's running totals."""

    spent_usd: Decimal
    """Billed plus estimated."""
    reserved_usd: Decimal
    """Attempts in flight (or abandoned mid-call), at their worst case."""

    @property
    def committed_usd(self) -> Decimal:
        """Everything the month must be able to pay for."""
        return self.spent_usd + self.reserved_usd


@dataclass(frozen=True)
class DayPosition:
    """One provider's ledger rows for a UTC day: what a lost daily counter is rebuilt from."""

    committed_micros: int
    """Reserved, billed and estimated rows, each rounded up to whole micro-dollars as a daily
    counter holds it: everything the day must pay for."""
    in_flight: frozenset[str]
    """Keys (see :func:`attempt_key`) of the rows still ``reserved``, counted at their worst case."""
    settled_rows: int
    """Rows already billed or estimated."""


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


def day_bounds(at: datetime) -> tuple[datetime, datetime]:
    """Return ``[start, end)`` of the UTC day containing ``at``.

    Args:
        at: A timezone-aware time.

    Returns:
        Day start and next day start, both UTC.
    """
    utc = at.astimezone(UTC)
    start = datetime(utc.year, utc.month, utc.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


_SETTLED = [LedgerState.BILLED.value, LedgerState.ESTIMATED.value]


class CostLedger:
    """Reads and writes ``llm_cost_ledger`` and its monthly totals."""

    def __init__(self, db: ConnectionSource, *, timeout_s: float) -> None:
        """Create the ledger.

        Args:
            db: Connection source.
            timeout_s: Statement timeout.
        """
        self._db = db
        self._timeout = timeout_s

    async def reserve(
        self,
        *,
        call_id: uuid.UUID,
        request_id: str,
        provider: str,
        model: str,
        tier: str,
        worst_case_usd: Decimal,
        input_token_bound: int,
        max_output_tokens: int,
        at: datetime,
        monthly_cap_usd: Decimal,
        spend_flag_scope: str | None = None,
    ) -> LedgerHold:
        """Write a ``reserved`` row at the worst case, if the month can pay for it.

        One transaction locks the month's totals row, refuses while the durable spend
        flag of ``spend_flag_scope`` is engaged, refuses a request id that another call
        already used, checks ``committed + worst case <= cap`` and inserts the row.

        Args:
            call_id: Identifies the gateway call this attempt belongs to.
            request_id: The caller's request id.
            provider: Provider name.
            model: Model name.
            tier: Tier name.
            worst_case_usd: Upper bound on the attempt's cost.
            input_token_bound: Upper bound on input tokens (recorded with the row).
            max_output_tokens: The output token limit (recorded with the row).
            at: When the attempt starts (selects the month and the day).
            monthly_cap_usd: The month's cap (illustrative, not production).
            spend_flag_scope: The spend-cap scope whose durable flag (``spend_cap_flags``)
                is read in this transaction, or ``None`` to skip it. The flag is read here
                even when Redis reads clear, so an engage that reached Postgres but not the
                Redis key the caller reads still stops the call.

        Returns:
            The hold to settle, estimate or release.

        Raises:
            SpendCapEngagedError: The durable spend flag of ``spend_flag_scope`` is engaged.
            DuplicateRequestError: The request id belongs to another call that may have billed.
            MonthlyCapReachedError: The month cannot pay for this attempt's worst case.
        """
        worst = to_non_negative_money(worst_case_usd)
        cap = to_non_negative_money(monthly_cap_usd)
        month = month_bounds(at)[0].date()
        async with self._db.acquire() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO llm_spend_months (month) VALUES ($1) ON CONFLICT (month) DO NOTHING",
                month,
                timeout=self._timeout,
            )
            totals = await conn.fetchrow(
                "SELECT spent_usd, reserved_usd FROM llm_spend_months WHERE month = $1 FOR UPDATE",
                month,
                timeout=self._timeout,
            )
            if totals is None:  # the insert above guarantees the row; refuse rather than guess
                raise RuntimeError(f"monthly totals row for {month} is missing")
            if spend_flag_scope is not None and await conn.fetchval(
                "SELECT engaged FROM spend_cap_flags WHERE scope = $1",
                spend_flag_scope,
                timeout=self._timeout,
            ):
                raise SpendCapEngagedError(
                    f"spend cap engaged for scope {spend_flag_scope!r} (durable record; Redis read clear)"
                )
            used = await conn.fetchval(
                """
                SELECT 1 FROM llm_cost_ledger
                WHERE request_id = $1 AND call_id IS DISTINCT FROM $2 AND state <> 'released'
                LIMIT 1
                """,
                request_id,
                call_id,
                timeout=self._timeout,
            )
            if used:
                raise DuplicateRequestError(request_id)
            spent = Decimal(str(totals["spent_usd"]))
            in_flight = Decimal(str(totals["reserved_usd"]))
            if spent + in_flight + worst > cap:
                raise MonthlyCapReachedError(
                    f"month spent ${spent} + in flight ${in_flight} + worst case ${worst} > cap ${cap}",
                    cap_reached=worst <= cap < spent + worst,
                )
            inserted = await conn.fetchval(
                """
                INSERT INTO llm_cost_ledger
                    (request_id, provider, model, tier, call_id, state,
                     input_tokens, output_tokens, cost_usd, occurred_at)
                VALUES ($1, $2, $3, $4, $5, 'reserved', $6, $7, $8, $9)
                ON CONFLICT (request_id, provider, model) DO UPDATE
                SET tier = EXCLUDED.tier, call_id = EXCLUDED.call_id, state = 'reserved',
                    input_tokens = EXCLUDED.input_tokens, output_tokens = EXCLUDED.output_tokens,
                    cache_read_tokens = 0, cache_write_tokens = 0,
                    cost_usd = EXCLUDED.cost_usd, occurred_at = EXCLUDED.occurred_at, recorded_at = now()
                WHERE llm_cost_ledger.state = 'released'
                RETURNING true
                """,
                request_id,
                provider,
                model,
                tier,
                call_id,
                input_token_bound,
                max_output_tokens,
                worst,
                at,
                timeout=self._timeout,
            )
            if not inserted:
                raise DuplicateRequestError(request_id)
        return LedgerHold(
            request_id=request_id,
            provider=provider,
            model=model,
            call_id=call_id,
            worst_case_usd=worst,
            occurred_at=at,
        )

    async def settle(self, hold: LedgerHold, usage: Usage, cost_usd: Decimal) -> None:
        """Mark a hold ``billed`` at the exact cost of the usage the provider reported.

        Args:
            hold: From :meth:`reserve`.
            usage: Reported usage.
            cost_usd: Its price.
        """
        await self._finish(hold, LedgerState.BILLED, to_non_negative_money(cost_usd), usage)

    async def mark_estimated(self, hold: LedgerHold) -> None:
        """Mark a hold ``estimated``: billing is unknown, so it stays at its worst case.

        Args:
            hold: From :meth:`reserve`.
        """
        await self._finish(hold, LedgerState.ESTIMATED, hold.worst_case_usd, None)

    async def release(self, hold: LedgerHold) -> None:
        """Mark a hold ``released`` at zero: the provider certainly did not bill.

        Args:
            hold: From :meth:`reserve`.
        """
        await self._finish(hold, LedgerState.RELEASED, Decimal(0), None)

    async def _finish(self, hold: LedgerHold, state: LedgerState, cost: Decimal, usage: Usage | None) -> None:
        async with self._db.acquire() as conn:
            await conn.execute(
                """
                UPDATE llm_cost_ledger
                SET state = $5, cost_usd = $6,
                    input_tokens = COALESCE($7, input_tokens),
                    output_tokens = COALESCE($8, output_tokens),
                    cache_read_tokens = COALESCE($9, cache_read_tokens),
                    cache_write_tokens = COALESCE($10, cache_write_tokens),
                    recorded_at = now()
                WHERE request_id = $1 AND provider = $2 AND model = $3 AND call_id = $4
                  AND state = 'reserved'
                """,
                hold.request_id,
                hold.provider,
                hold.model,
                hold.call_id,
                state.value,
                cost,
                None if usage is None else usage.input_tokens,
                None if usage is None else usage.output_tokens,
                None if usage is None else usage.cache_read_tokens,
                None if usage is None else usage.cache_write_tokens,
                timeout=self._timeout,
            )

    async def record(self, entry: LedgerEntry) -> bool:
        """Insert one settled row directly; a duplicate (request id, provider, model) is ignored.

        For spend that happened outside the gateway (an import, a backfill, a test).
        The gateway itself always goes through :meth:`reserve`.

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
                    (request_id, provider, model, tier, call_id, state, input_tokens, output_tokens,
                     cache_read_tokens, cache_write_tokens, cost_usd, occurred_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                ON CONFLICT (request_id, provider, model) DO NOTHING
                RETURNING true
                """,
                entry.request_id,
                entry.provider,
                entry.model,
                entry.tier,
                entry.call_id,
                entry.state.value,
                entry.usage.input_tokens,
                entry.usage.output_tokens,
                entry.usage.cache_read_tokens,
                entry.usage.cache_write_tokens,
                cost,
                entry.occurred_at,
                timeout=self._timeout,
            )
        return bool(inserted)

    async def month_total(self, at: datetime, *, tier: str | None = None) -> Decimal:
        """Sum billed and estimated spend for the UTC month containing ``at``.

        Attempts still in flight are not included; see :meth:`month_position`.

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
                WHERE occurred_at >= $1 AND occurred_at < $2 AND state = ANY($4::text[])
                  AND ($3::text IS NULL OR tier = $3)
                """,
                start,
                end,
                tier,
                _SETTLED,
                timeout=self._timeout,
            )
        return to_non_negative_money(Decimal(str(total)))

    async def month_position(self, at: datetime) -> MonthPosition:
        """Read the running totals of the UTC month containing ``at``.

        Args:
            at: Any time in the month.

        Returns:
            Spent and reserved totals (zero for a month with no attempts).
        """
        month = month_bounds(at)[0].date()
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT spent_usd, reserved_usd FROM llm_spend_months WHERE month = $1",
                month,
                timeout=self._timeout,
            )
        if row is None:
            return MonthPosition(Decimal(0), Decimal(0))
        return MonthPosition(Decimal(str(row["spent_usd"])), Decimal(str(row["reserved_usd"])))

    async def day_total(self, provider: str, at: datetime) -> Decimal:
        """Sum one provider's committed spend (reserved, billed, estimated) for a UTC day.

        Args:
            provider: Provider name.
            at: Any time in the day.

        Returns:
            Exact total in USD.
        """
        start, end = day_bounds(at)
        async with self._db.acquire() as conn:
            total = await conn.fetchval(
                """
                SELECT COALESCE(SUM(cost_usd), 0) FROM llm_cost_ledger
                WHERE provider = $1 AND occurred_at >= $2 AND occurred_at < $3
                """,
                provider,
                start,
                end,
                timeout=self._timeout,
            )
        return to_non_negative_money(Decimal(str(total)))

    async def day_position(self, provider: str, at: datetime) -> DayPosition:
        """Read one provider's rows for the UTC day containing ``at``, as one snapshot.

        This is what a lost daily counter is rebuilt from: the committed total, and which
        of the attempts in it are still in flight (so that their own reservations on the
        rebuilt counter do not count them a second time).

        Args:
            provider: Provider name.
            at: Any time in the day.

        Returns:
            The day's committed total in micro-dollars, its attempts in flight and how many
            rows settled.
        """
        start, end = day_bounds(at)
        async with self._db.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT COALESCE(SUM(CEIL(cost_usd * $5::numeric)), 0)::bigint AS committed,
                       COUNT(*) FILTER (WHERE state = ANY($4::text[])) AS settled,
                       COALESCE(
                           array_agg(call_id::text || ':' || model)
                               FILTER (WHERE state = 'reserved' AND call_id IS NOT NULL),
                           '{}'
                       ) AS in_flight
                FROM llm_cost_ledger
                WHERE provider = $1 AND occurred_at >= $2 AND occurred_at < $3
                """,
                provider,
                start,
                end,
                _SETTLED,
                MICROS_PER_USD,
                timeout=self._timeout,
            )
        if row is None:  # an aggregate always returns a row; refuse rather than guess
            raise RuntimeError(f"day position for {provider!r} unreadable")
        return DayPosition(
            committed_micros=int(row["committed"]),
            in_flight=frozenset(row["in_flight"]),
            settled_rows=int(row["settled"]),
        )
