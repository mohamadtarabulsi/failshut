"""The gateway: one fail-closed pipeline in front of every LLM call.

Order of gates for each call::

    spend flag (fast refusal, before any work)
    PII scrub of every message (in a worker thread, off the event loop)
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
a dropped connection, a broken reply). A call cancelled while the provider runs keeps its
row at the worst case, as estimated.

Cancelling the caller never interrupts the bookkeeping. The steps before the provider call
(the ledger row, the daily reservation, the flag re-check) and the settling after it run
as their own task: a caller cancelled during the first is undone (the row released, the
reservation returned) once it finishes, and the second finishes on its own. A cancel
scope that cancels again at every await (as anyio's does) cannot leave a row ``reserved``.
Call :meth:`Gateway.drain` before closing the pool, so this work is not cut off.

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
from typing import Any, TypeVar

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

_T = TypeVar("_T")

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
        # Bookkeeping tasks (see _run_to_end), held until they finish so none is collected
        # or cut off: drain() waits for the ones that outlived a cancelled caller.
        self._background: set[asyncio.Task[Any]] = set()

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
        # Scrubbing a long message takes CPU time; a worker thread keeps the event loop free.
        prepared = await asyncio.to_thread(self._prepare, request)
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
            # Not validated again: a placeholder is longer than most values it replaces, so
            # a message at the caller-facing size bound can outgrow it once scrubbed.
            messages.append(Message.model_construct(role=message.role, content=text))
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
        admission = self._spawn(self._admit(spec, prepared, worst, bound))
        try:
            await asyncio.wait({admission})
        except asyncio.CancelledError:
            # The caller gave up while the attempt was being admitted: once admission ends,
            # return what it holds. The provider is never called.
            breaker.release(permit)
            await self._run_to_end(self._undo_admission(admission))
            raise
        try:
            hold, reservation = admission.result()
        except BaseException:
            breaker.release(permit)
            raise
        # From here money may move: the ledger row and the daily reservation already count it.
        try:
            response = await self._call_provider(provider, provider_request, breaker, permit)
        except ProviderError as exc:
            await self._run_to_end(self._close_failed(spec, prepared, hold, reservation, exc))
            raise
        except Exception:
            # A provider broke its contract: billing is unknown, keep the worst case.
            await self._run_to_end(self._estimate(hold, prepared))
            raise
        except asyncio.CancelledError:
            await self._run_to_end(self._estimate(hold, prepared))
            raise
        attempts.append((spec.name, "ok"))
        cost = cost_usd(spec.price, response.usage)
        await self._run_to_end(self._settle(hold, reservation, response.usage, cost, prepared))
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

    async def _admit(
        self, spec: ModelSpec, prepared: _Prepared, worst: Decimal, bound: int
    ) -> tuple[LedgerHold, Reservation]:
        """Ledger row, daily reservation, flag re-check; a step that fails undoes the ones before it."""
        hold = await self._reserve_ledger(spec, prepared, worst, bound)
        try:
            reservation = await self._daily_cap.reserve(spec.provider, worst, attempt=hold.attempt)
        except DailyCapReachedError:
            # A refusal takes the attempt out of a rebuilt counter itself.
            await self._ledger_write(self._ledger.release(hold), hold)
            raise
        except BaseException:
            await self._ledger_write(self._ledger.release(hold), hold)
            # A counter rebuilt while the row was reserved may count it: take it back out,
            # after the release so that no later rebuild counts it again. In the background,
            # so the refusal does not wait on a Redis that may be down.
            withdraw = self._spawn(self._daily_cap.withdraw(spec.provider, worst, attempt=hold.attempt))
            withdraw.add_done_callback(_log_abandoned_failure)
            raise
        try:
            # The last gate before money moves: a flag set by another worker meanwhile stops it.
            await self._spend_cap.check()
        except BaseException:
            await self._release(hold, reservation)
            raise
        return hold, reservation

    async def _undo_admission(self, admission: asyncio.Task[tuple[LedgerHold, Reservation]]) -> None:
        """Wait for an admission whose caller was cancelled; release what it reserved."""
        try:
            hold, reservation = await admission
        except (Exception, asyncio.CancelledError):  # noqa: BLE001 - its own steps undid it
            return  # it reserved nothing, or undid what it had reserved
        await self._release(hold, reservation)

    async def _release(self, hold: LedgerHold, reservation: Reservation) -> None:
        """The provider certainly did not bill: return the daily reservation, release the row at zero."""
        await self._daily_cap.release(reservation)
        await self._ledger_write(self._ledger.release(hold), hold)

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
                "gateway.ledger_unavailable_refusing", request_id=prepared.request.request_id, error=repr(exc)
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
            await self._release(hold, reservation)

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
                error=repr(exc),
            )
            return False
        return True

    def _spawn(self, work: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
        """Run ``work`` as its own task, held until it finishes."""
        task = asyncio.ensure_future(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _run_to_end(self, work: Coroutine[Any, Any, _T]) -> _T:
        """Run money bookkeeping that cancelling the caller cannot interrupt.

        The caller waits for it. A caller cancelled meanwhile stops waiting, and the work
        carries on (:meth:`drain` waits for it); if it then fails, the failure is logged,
        since no caller is left to see it.

        Returns:
            What ``work`` returns.
        """
        task = self._spawn(work)
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            task.add_done_callback(_log_abandoned_failure)
            raise
        return task.result()

    async def drain(self, *, timeout_s: float = 5.0) -> bool:
        """Wait for the ledger and counter updates still running; call before closing the pool.

        Some may have outlived a caller that was cancelled; they still need the pool.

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
            logger.critical("gateway.spend_evaluation_failed", error=repr(exc))
            await self._spend_cap.engage(reason="spend cap could not be evaluated", actor="gateway")


def _log_abandoned_failure(task: asyncio.Task[Any]) -> None:
    """Log the failure of bookkeeping whose caller was cancelled before it finished."""
    if not task.cancelled() and task.exception() is not None:
        logger.critical("gateway.background_update_failed", error=repr(task.exception()))
