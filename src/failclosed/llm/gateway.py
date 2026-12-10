"""The gateway: one fail-closed pipeline in front of every LLM call.

Order of gates for each call::

    spend flag (fast refusal, before any work)
    PII scrub of every message
    cache guard (prefix from declared static blocks only)
    for each model in the tier, most preferred first:
        circuit breaker  (open -> try next model)
        ledger row       (reserved at the worst case; durable spend flag engaged -> refuse;
                          month over cap -> try next model)
        daily cap        (reserve the worst case; over cap -> try next model; unreadable -> refuse)
        spend flag       (re-checked: closes the race with a flag set mid-pipeline)
        provider call    (retryable failure -> try next model)
    settle the ledger row and the daily counter, budget alerts, spend-cap evaluation

The ledger row is written before the provider is called, in the transaction that checks
the monthly cap. If it cannot be written, the call is not made: money never moves
without a row that counts it. After the call the row is settled to the exact cost of the
usage the provider reported (a success, or a billed refusal), released at zero (a failure
the provider certainly did not bill), or kept at the worst case as estimated (a timeout,
a dropped connection, a broken reply). A cancelled call keeps its row at the worst case.

A request id is used once: a later call with the same id is refused before any provider
is called, so a retried or replayed request cannot bill twice.

A model whose worst case does not fit under the monthly cap (counting attempts in flight
at their worst case) is skipped like one over its daily cap, so concurrent calls cannot pass
the cap together. When the month's settled spend alone leaves no room for a call that no
model in its tier can fit, the cap is reached: the spend flag engages and stays engaged,
even into the next month, until an operator clears it. A call crowded out only by calls in
flight, or whose worst case is larger than the whole cap, is refused without engaging it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import structlog

from failclosed.core.clock import Clock, SystemClock
from failclosed.core.db import DB_ERRORS
from failclosed.llm.budgets import BudgetMonitor
from failclosed.llm.cache_guard import CachedPrefix, StaticBlockRegistry, build_cached_prefix
from failclosed.llm.circuit_breaker import BreakerRegistry, CircuitBreaker, Permit
from failclosed.llm.daily_cap import DailyCap, Reservation
from failclosed.llm.errors import (
    BreakerOpenError,
    DailyCapReachedError,
    LedgerUnavailableError,
    MonthlyCapReachedError,
    NoModelAvailableError,
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    SpendCapEngagedError,
)
from failclosed.llm.ledger import CostLedger, LedgerHold
from failclosed.llm.pii import ScrubReport, scrub_text
from failclosed.llm.pricing import cost_usd, worst_case_cost_usd
from failclosed.llm.providers.base import Provider
from failclosed.llm.router import ModelSpec, TierRouter
from failclosed.llm.spend_cap import SpendCapGuard
from failclosed.llm.types import (
    GatewayResponse,
    LLMRequest,
    Message,
    ProviderRequest,
    ProviderResponse,
    Usage,
)

logger = structlog.get_logger(__name__)

_TIMEOUT_GRACE_S = 1.0
_PER_MESSAGE_TOKEN_OVERHEAD = 8


def input_token_bound(request: ProviderRequest) -> int:
    """Upper bound on input tokens: one per UTF-8 byte, plus per-message overhead.

    Byte-level tokenizers never emit more tokens than bytes, so this cannot under-count.

    Args:
        request: The provider request.

    Returns:
        The bound.
    """
    texts = [block["text"] for block in request.system] + [m.content for m in request.messages]
    payload = sum(len(text.encode("utf-8")) for text in texts)
    return payload + _PER_MESSAGE_TOKEN_OVERHEAD * (len(texts) + 1)


def _checked_reply(provider: Provider, reply: object) -> ProviderResponse:
    """Return ``reply`` if it is a :class:`ProviderResponse`; anything else broke the contract.

    Raises:
        TypeError: The reply cannot be priced, so billing is unknown.
    """
    if not isinstance(reply, ProviderResponse):
        raise TypeError(f"provider {provider.name!r} returned {type(reply).__name__}, not a ProviderResponse")
    return reply


@dataclass(frozen=True)
class _Prepared:
    request: LLMRequest
    messages: tuple[Message, ...]
    prefix: CachedPrefix
    redactions: int
    call_id: uuid.UUID


class Gateway:
    """Runs every LLM call through the fail-closed pipeline."""

    def __init__(
        self,
        *,
        providers: Mapping[str, Provider],
        router: TierRouter,
        breakers: BreakerRegistry,
        daily_cap: DailyCap,
        spend_cap: SpendCapGuard,
        ledger: CostLedger,
        static_blocks: StaticBlockRegistry,
        provider_timeout_s: float,
        budgets: BudgetMonitor | None = None,
        clock: Clock | None = None,
    ) -> None:
        """Wire the gateway.

        Args:
            providers: Provider name -> provider.
            router: Tier -> models.
            breakers: One breaker per model.
            daily_cap: Per-provider daily caps.
            spend_cap: Global spend cap and flag; its cap is the monthly cap.
            ledger: Durable cost ledger.
            static_blocks: Declared static prompt blocks.
            provider_timeout_s: Timeout for each provider call.
            budgets: Optional monthly tier budgets with alerts.
            clock: Time source.
        """
        self._providers = dict(providers)
        self._router = router
        self._breakers = breakers
        self._daily_cap = daily_cap
        self._spend_cap = spend_cap
        self._ledger = ledger
        self._blocks = static_blocks
        self._timeout = provider_timeout_s
        self._budgets = budgets
        self._clock = clock or SystemClock()
        # Ledger updates that outlive a cancelled caller; held so they are not collected.
        self._background: set[asyncio.Task[None]] = set()

    async def complete(self, request: LLMRequest) -> GatewayResponse:
        """Run one call through the pipeline.

        Args:
            request: The caller's request.

        Returns:
            The response, with cost, prefix hash and the models tried.

        Raises:
            GatewayRefusedError: A gate refused (spend flag, cache guard, a reused request id,
                the ledger unavailable, every model unavailable ...).
            ProviderError: A non-retryable provider failure (e.g. a malformed request).
        """
        await self._spend_cap.check()
        prepared = self._prepare(request)
        attempts: list[tuple[str, str]] = []
        over_month: list[MonthlyCapReachedError] = []
        for spec in self._router.models_for(request.tier):
            try:
                return await self._attempt(spec, prepared, attempts)
            except (BreakerOpenError, DailyCapReachedError) as exc:
                attempts.append((spec.name, exc.reason))
            except MonthlyCapReachedError as exc:
                attempts.append((spec.name, exc.reason))
                over_month.append(exc)
            except ProviderError as exc:
                attempts.append((spec.name, type(exc).__name__))
                if not exc.retryable:
                    raise
            logger.warning("gateway.fallback", tier=request.tier, model=spec.name, outcome=attempts[-1][1])
        if any(exc.cap_reached for exc in over_month):
            await self._spend_cap.engage(
                reason=f"monthly cap reached: no model in tier {request.tier!r} fits", actor="gateway"
            )
            raise SpendCapEngagedError(f"monthly cap reached for tier {request.tier!r}: {attempts}")
        raise NoModelAvailableError(request.tier, attempts)

    def _prepare(self, request: LLMRequest) -> _Prepared:
        report = ScrubReport()
        messages: list[Message] = []
        for message in request.messages:
            text, sub = scrub_text(message.content)
            report.merge(sub)
            messages.append(Message(role=message.role, content=text))
        if report.total:
            logger.info("gateway.pii_scrubbed", request_id=request.request_id, counts=dict(report.counts))
        prefix = build_cached_prefix(self._blocks, request.static_blocks)
        return _Prepared(
            request=request,
            messages=tuple(messages),
            prefix=prefix,
            redactions=report.total,
            call_id=uuid.uuid4(),
        )

    async def _attempt(
        self, spec: ModelSpec, prepared: _Prepared, attempts: list[tuple[str, str]]
    ) -> GatewayResponse:
        provider = self._providers.get(spec.provider)
        if provider is None:
            raise ProviderUnavailableError(f"no provider registered as {spec.provider!r}")
        provider_request = ProviderRequest(
            request_id=prepared.request.request_id,
            model=spec.name,
            system=prepared.prefix.system,
            messages=prepared.messages,
            max_output_tokens=prepared.request.max_output_tokens,
            timeout_s=self._timeout,
        )
        bound = input_token_bound(provider_request)
        worst = worst_case_cost_usd(
            spec.price, input_tokens=bound, max_output_tokens=provider_request.max_output_tokens
        )
        breaker = self._breakers.get(spec.name)
        permit = breaker.acquire()
        try:
            hold = await self._reserve_ledger(spec, prepared, worst, bound)
        except BaseException:
            breaker.release(permit)
            raise
        try:
            reservation = await self._daily_cap.reserve(spec.provider, worst, already_in_ledger=True)
        except BaseException:
            breaker.release(permit)
            await self._ledger_write(self._ledger.release(hold), hold)
            raise
        try:
            # The last gate before money moves: a flag set by another worker meanwhile stops it.
            await self._spend_cap.check()
        except BaseException:
            breaker.release(permit)
            await self._daily_cap.release(reservation)
            await self._ledger_write(self._ledger.release(hold), hold)
            raise
        # From here money may move: the ledger row and the daily reservation already count it.
        try:
            response = await self._call_provider(provider, provider_request, breaker, permit)
        except ProviderError as exc:
            await self._close_failed(spec, prepared, hold, reservation, exc)
            raise
        except Exception:
            # A provider broke its contract: billing is unknown, keep the worst case.
            await self._estimate(hold, prepared)
            raise
        except asyncio.CancelledError:
            await self._estimate_while_cancelled(hold, prepared)
            raise
        attempts.append((spec.name, "ok"))
        cost = cost_usd(spec.price, response.usage)
        await self._settle(hold, reservation, response.usage, cost, prepared)
        return GatewayResponse(
            request_id=prepared.request.request_id,
            tier=prepared.request.tier,
            model=spec.name,
            provider=spec.provider,
            text=response.text,
            usage=response.usage,
            cost_usd=cost,
            prefix_sha256=prepared.prefix.sha256,
            pii_redactions=prepared.redactions,
            attempts=tuple(attempts),
        )

    async def _reserve_ledger(
        self, spec: ModelSpec, prepared: _Prepared, worst: Decimal, bound: int
    ) -> LedgerHold:
        try:
            return await self._ledger.reserve(
                call_id=prepared.call_id,
                request_id=prepared.request.request_id,
                provider=spec.provider,
                model=spec.name,
                tier=prepared.request.tier,
                worst_case_usd=worst,
                input_token_bound=bound,
                max_output_tokens=prepared.request.max_output_tokens,
                at=self._clock.now(),
                monthly_cap_usd=self._spend_cap.cap_usd,
                spend_flag_scope=self._spend_cap.scope,
            )
        except SpendCapEngagedError:
            # Redis read clear a moment ago, but the durable record is engaged.
            logger.critical(
                "gateway.spend_flag_redis_stale_refusing",
                request_id=prepared.request.request_id,
                scope=self._spend_cap.scope,
                redis_key=self._spend_cap.redis_key,
            )
            raise
        except DB_ERRORS as exc:
            logger.critical(
                "gateway.ledger_unavailable_refusing", request_id=prepared.request.request_id, error=str(exc)
            )
            raise LedgerUnavailableError("the ledger row could not be written: the call is not made") from exc

    async def _close_failed(
        self,
        spec: ModelSpec,
        prepared: _Prepared,
        hold: LedgerHold,
        reservation: Reservation,
        exc: ProviderError,
    ) -> None:
        if exc.usage is not None:
            # The provider said what it billed (a refusal that consumed tokens): record exactly that.
            await self._settle(hold, reservation, exc.usage, cost_usd(spec.price, exc.usage), prepared)
        elif exc.billing_ambiguous:
            await self._estimate(hold, prepared)
        else:
            await self._daily_cap.release(reservation)
            await self._ledger_write(self._ledger.release(hold), hold)

    async def _settle(
        self, hold: LedgerHold, reservation: Reservation, usage: Usage, cost: Decimal, prepared: _Prepared
    ) -> None:
        await self._daily_cap.settle(reservation, cost)
        if await self._ledger_write(self._ledger.settle(hold, usage, cost), hold):
            await self._after_spend(prepared)

    async def _estimate(self, hold: LedgerHold, prepared: _Prepared) -> None:
        logger.warning(
            "gateway.billing_unknown",
            request_id=hold.request_id,
            model=hold.model,
            recorded_usd=str(hold.worst_case_usd),
        )
        if await self._ledger_write(self._ledger.mark_estimated(hold), hold):
            await self._after_spend(prepared)

    async def _ledger_write(self, write: Coroutine[Any, Any, None], hold: LedgerHold) -> bool:
        """Run a ledger update; on failure the row simply stays ``reserved`` at its worst case."""
        try:
            await write
        except DB_ERRORS as exc:
            logger.critical(
                "gateway.ledger_update_failed",
                request_id=hold.request_id,
                model=hold.model,
                held_usd=str(hold.worst_case_usd),
                error=str(exc),
            )
            return False
        return True

    async def _estimate_while_cancelled(self, hold: LedgerHold, prepared: _Prepared) -> None:
        """Mark ``hold`` estimated even though the calling task is being cancelled.

        The row already counts the worst case, so this only records why. It runs as its
        own task, so a second cancellation of the caller does not abandon it.
        """
        task = asyncio.ensure_future(self._estimate(hold, prepared))
        self._background.add(task)
        task.add_done_callback(self._background_done)
        await asyncio.wait({task})

    async def drain(self, *, timeout_s: float = 5.0) -> bool:
        """Wait for ledger updates that outlived their callers; call before closing the pool.

        Args:
            timeout_s: Longest wait.

        Returns:
            ``True`` when none is left pending.
        """
        pending = set(self._background)
        if pending:
            _, still = await asyncio.wait(pending, timeout=timeout_s)
            if still:
                logger.critical("gateway.ledger_updates_abandoned", pending=len(still))
                return False
        return True

    def _background_done(self, task: asyncio.Task[None]) -> None:
        self._background.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.critical("gateway.background_update_failed", error=repr(task.exception()))

    async def _call_provider(
        self, provider: Provider, request: ProviderRequest, breaker: CircuitBreaker, permit: Permit
    ) -> ProviderResponse:
        try:
            async with asyncio.timeout(request.timeout_s + _TIMEOUT_GRACE_S):
                response = _checked_reply(provider, await provider.complete(request))
        except TimeoutError as exc:
            # The provider ignored its own timeout; treat it exactly like a provider timeout.
            timeout = ProviderTimeoutError(f"{request.model} exceeded {request.timeout_s}s")
            breaker.record_failure(permit, timeout)
            raise timeout from exc
        except Exception as exc:
            # Provider errors count by their own rules; anything else broke the contract.
            breaker.record_failure(permit, exc)
            raise
        except BaseException:
            breaker.release(permit)
            raise
        breaker.record_success(permit)
        return response

    async def _after_spend(self, prepared: _Prepared) -> None:
        """Budget alerts, then the spend-cap evaluation. An alert sink can never skip the evaluation."""
        if self._budgets is not None:
            try:
                await self._budgets.check(prepared.request.tier, self._clock.now())
            except Exception as exc:  # noqa: BLE001 - an alert must never break accounting
                logger.error("gateway.budget_check_failed", tier=prepared.request.tier, error=repr(exc))
        try:
            await self._spend_cap.evaluate()
        except DB_ERRORS as exc:
            logger.critical("gateway.spend_evaluation_failed", error=str(exc))
            await self._spend_cap.engage(reason="spend cap could not be evaluated", actor="gateway")
