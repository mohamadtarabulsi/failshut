"""The gateway: one fail-closed pipeline in front of every LLM call.

Order of gates for each call::

    spend flag
    PII scrub of every message
    cache guard (prefix from declared static blocks only)
    for each model in the tier, most preferred first:
        circuit breaker  (open -> next model)
        ledger row       (worst case; flag engaged -> refuse; month over cap -> next model)
        daily cap        (over cap -> next model; unreadable -> refuse)
        spend flag       (re-check)
        provider call    (retryable failure -> next model)
    settle ledger row and daily counter, budget alerts, spend-cap evaluation

Bookkeeping runs in its own task, so cancelling the caller cannot interrupt it.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import itertools
import random
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, TypeVar

import structlog

from agentfuse.core.backoff import backoff_delay, full_jitter
from agentfuse.core.clock import Clock, SystemClock
from agentfuse.core.db import DB_ERRORS
from agentfuse.llm.budgets import BudgetMonitor
from agentfuse.llm.cache_guard import CachedPrefix, StaticBlockRegistry, build_cached_prefix
from agentfuse.llm.circuit_breaker import BreakerRegistry, CircuitBreaker, Permit
from agentfuse.llm.daily_cap import DailyCap, Reservation
from agentfuse.llm.errors import (
    BreakerOpenError,
    DailyCapReachedError,
    GatewayClosedError,
    LedgerUnavailableError,
    MonthlyCapReachedError,
    NoModelAvailableError,
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    SpendCapEngagedError,
)
from agentfuse.llm.ledger import CostLedger, LedgerHold, LedgerState
from agentfuse.llm.pii import ScrubReport, scrub_text
from agentfuse.llm.pricing import cost_usd, worst_case_cost_usd
from agentfuse.llm.providers.base import Provider
from agentfuse.llm.router import ModelSpec, TierRouter
from agentfuse.llm.spend_cap import SpendCapGuard
from agentfuse.llm.types import (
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

# Scrub short requests on the loop, long ones in one thread (GIL-bound).
_INLINE_SCRUB_CHARS = 1024
_SCRUB_THREADS = 1

# Ledger update retry backoff (illustrative).
_RETRY_BASE_S = 0.1
_RETRY_CAP_S = 2.0
_JITTER = random.Random()  # noqa: S311 - jitter, not cryptography

# drain() poll interval while an attempt has no bookkeeping task yet.
_DRAIN_POLL_S = 0.01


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
    """Return ``reply`` if it is a :class:`ProviderResponse`.

    Raises:
        TypeError: The reply cannot be priced, so billing is unknown.
    """
    if not isinstance(reply, ProviderResponse):
        raise TypeError(f"provider {provider.name!r} returned {type(reply).__name__}, not a ProviderResponse")
    return reply


def _recorded_cost(spec: ModelSpec, hold: LedgerHold, usage: Usage, billed_usd: Decimal | None) -> Decimal:
    """Price of ``usage``, or the provider's reported charge if higher."""
    priced = cost_usd(spec.price, usage)
    if billed_usd is None or not billed_usd.is_finite() or billed_usd <= priced:
        return priced
    logger.warning(
        "gateway.charge_above_prices",
        request_id=hold.request_id,
        model=spec.name,
        reported_usd=str(billed_usd),
        priced_usd=str(priced),
    )
    return billed_usd


@dataclass(frozen=True)
class _Prepared:
    request: LLMRequest
    messages: tuple[Message, ...]
    prefix: CachedPrefix
    redactions: int
    call_id: uuid.UUID


@dataclass(frozen=True, eq=False)  # each write is its own: hashed by identity
class _RowWrite:
    """The final state an attempt's ``reserved`` ledger row is to be written in."""

    hold: LedgerHold
    state: LedgerState
    cost: Decimal
    usage: Usage | None = None

    @classmethod
    def billed(cls, hold: LedgerHold, usage: Usage, cost: Decimal) -> _RowWrite:
        return cls(hold, LedgerState.BILLED, cost, usage)

    @classmethod
    def estimated(cls, hold: LedgerHold) -> _RowWrite:
        return cls(hold, LedgerState.ESTIMATED, hold.worst_case_usd)

    @classmethod
    def released(cls, hold: LedgerHold) -> _RowWrite:
        return cls(hold, LedgerState.RELEASED, Decimal(0))

    def log_fields(self) -> dict[str, object]:
        """What an operator needs to write the row by hand."""
        return {
            "request_id": self.hold.request_id,
            "call_id": str(self.hold.call_id),
            "provider": self.hold.provider,
            "model": self.hold.model,
            "state": self.state.value,
            "cost_usd": str(self.cost),
            "held_usd": str(self.hold.worst_case_usd),
            "usage": None if self.usage is None else self.usage.model_dump(),
        }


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
        # Bookkeeping tasks, held until done; drain() waits for them.
        self._background: set[asyncio.Task[Any]] = set()
        # Ledger writes not landed yet, and the tasks retrying them.
        self._unwritten: set[_RowWrite] = set()
        self._retries: set[asyncio.Task[None]] = set()
        # Attempts whose bookkeeping task may not exist yet.
        self._attempts_open = 0
        self._closing = False  # drain() was called: no new calls
        self._abandoned = False  # drain() gave up: retries stop
        self._scrub_loop: asyncio.AbstractEventLoop | None = None
        self._scrub_slots = asyncio.Semaphore(_SCRUB_THREADS)

    async def complete(self, request: LLMRequest) -> GatewayResponse:
        """Run one call through the pipeline.

        Args:
            request: The caller's request.

        Returns:
            The response, with cost, prefix hash and the models tried.

        Raises:
            GatewayRefusedError: A gate refused.
            ProviderError: A non-retryable provider failure.
        """
        self._refuse_if_closing()
        await self._spend_cap.check()
        prepared = await self._prepare_scrubbed(request)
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

    def _refuse_if_closing(self) -> None:
        if self._closing:
            raise GatewayClosedError("the gateway is shutting down: it takes no new calls")

    async def _prepare_scrubbed(self, request: LLMRequest) -> _Prepared:
        """Run :meth:`_prepare`: a short request on the loop, a long one in a worker thread."""
        if sum(len(message.content) for message in request.messages) <= _INLINE_SCRUB_CHARS:
            return self._prepare(request)
        loop = asyncio.get_running_loop()
        if self._scrub_loop is not loop:
            # A semaphore belongs to the first loop that waits on it.
            self._scrub_loop, self._scrub_slots = loop, asyncio.Semaphore(_SCRUB_THREADS)
        slots = self._scrub_slots
        await slots.acquire()
        try:
            # Like asyncio.to_thread: the thread sees the caller's context vars.
            work = functools.partial(contextvars.copy_context().run, self._prepare, request)
            scrubbed = loop.run_in_executor(None, work)
        except BaseException:
            slots.release()
            raise
        # Free the slot when the thread ends, even if the caller was cancelled.
        scrubbed.add_done_callback(lambda _: slots.release())
        return await asyncio.shield(scrubbed)

    def _prepare(self, request: LLMRequest) -> _Prepared:
        report = ScrubReport()
        messages: list[Message] = []
        for message in request.messages:
            text, sub = scrub_text(message.content)
            report.merge(sub)
            # Skip validation: placeholders can push a message past the size bound.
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
        self._refuse_if_closing()
        # Counted until its bookkeeping task exists, so drain() never misses it.
        self._attempts_open += 1
        try:
            return await self._run_attempt(spec, prepared, attempts, provider)
        finally:
            self._attempts_open -= 1

    async def _run_attempt(
        self, spec: ModelSpec, prepared: _Prepared, attempts: list[tuple[str, str]], provider: Provider
    ) -> GatewayResponse:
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
            # Caller gave up during admission: undo it once it ends; no provider call.
            breaker.release(permit)
            await self._run_to_end(self._undo_admission(admission))
            raise
        try:
            hold, reservation = admission.result()
        except BaseException:
            breaker.release(permit)
            raise
        # Money may move from here; row and reservation already count it.
        try:
            response = await self._call_provider(provider, provider_request, breaker, permit)
        except ProviderError as exc:
            await self._run_to_end(self._close_failed(spec, prepared, hold, reservation, exc))
            raise
        except Exception:
            # Broken contract: billing unknown, keep the worst case.
            await self._run_to_end(self._estimate(hold, prepared))
            raise
        except asyncio.CancelledError:
            await self._run_to_end(self._estimate(hold, prepared))
            raise
        attempts.append((spec.name, "ok"))
        cost = _recorded_cost(spec, hold, response.usage, response.billed_usd)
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
        """Reserve ledger row and daily cap, re-check the flag; undo earlier steps on failure."""
        hold = await self._reserve_ledger(spec, prepared, worst, bound)
        try:
            # Use the row's own day, even if midnight has passed.
            reservation = await self._daily_cap.reserve(
                spec.provider, worst, attempt=hold.attempt, at=hold.occurred_at
            )
        except DailyCapReachedError:
            # A refusal takes the attempt out of a rebuilt counter itself.
            await self._finish_row(_RowWrite.released(hold))
            raise
        except BaseException:
            # A rebuilt counter may count the row: withdraw it after the release lands.
            withdraw = functools.partial(self._withdraw_later, spec.provider, worst, hold)
            await self._finish_row(_RowWrite.released(hold), then=withdraw)
            raise
        try:
            # Last gate before money moves: catch a flag set meanwhile.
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
            return
        await self._release(hold, reservation)

    async def _withdraw_later(self, provider: str, worst: Decimal, hold: LedgerHold) -> None:
        """Withdraw in the background, so a refusal never waits on Redis."""
        withdraw = self._spawn(
            self._daily_cap.withdraw(provider, worst, attempt=hold.attempt, at=hold.occurred_at)
        )
        withdraw.add_done_callback(_log_abandoned_failure)

    async def _release(self, hold: LedgerHold, reservation: Reservation) -> None:
        """Provider did not bill: return the reservation, release the row at zero."""
        await self._daily_cap.release(reservation)
        await self._finish_row(_RowWrite.released(hold))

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
            # Provider reported what it billed: record exactly that.
            cost = _recorded_cost(spec, hold, exc.usage, exc.billed_usd)
            await self._settle(hold, reservation, exc.usage, cost, prepared)
        elif exc.billing_ambiguous:
            await self._estimate(hold, prepared)
        else:
            await self._release(hold, reservation)

    async def _settle(
        self, hold: LedgerHold, reservation: Reservation, usage: Usage, cost: Decimal, prepared: _Prepared
    ) -> None:
        await self._daily_cap.settle(reservation, cost)
        await self._finish_row(
            _RowWrite.billed(hold, usage, cost), then=functools.partial(self._after_spend, prepared)
        )

    async def _estimate(self, hold: LedgerHold, prepared: _Prepared) -> None:
        logger.warning(
            "gateway.billing_unknown",
            request_id=hold.request_id,
            model=hold.model,
            recorded_usd=str(hold.worst_case_usd),
        )
        await self._finish_row(_RowWrite.estimated(hold), then=functools.partial(self._after_spend, prepared))

    async def _finish_row(
        self, write: _RowWrite, *, then: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Write an attempt's final ledger state, then run ``then``.

        On a database error, retry in the background until it lands or drain gives up.
        """
        self._unwritten.add(write)
        try:
            await self._write_row(write)
        except DB_ERRORS as exc:
            if self._abandoned:
                self._give_up(write, repr(exc))
                return
            logger.error("gateway.ledger_update_retrying", **write.log_fields(), error=repr(exc))
            retry = self._spawn(self._retry_row(write, then))
            self._retries.add(retry)
            retry.add_done_callback(self._retries.discard)
            retry.add_done_callback(_log_abandoned_failure)
            return
        except BaseException as exc:
            # Cancelled or a bug: no retry.
            self._give_up(write, _failure(exc))
            raise
        self._unwritten.discard(write)
        if then is not None:
            await then()

    async def _retry_row(self, write: _RowWrite, then: Callable[[], Awaitable[None]] | None) -> None:
        for retry in itertools.count():
            try:
                delay = backoff_delay(retry, base_s=_RETRY_BASE_S, cap_s=_RETRY_CAP_S)
                await asyncio.sleep(full_jitter(delay, _JITTER))
                await self._write_row(write)
            except DB_ERRORS as exc:
                if self._abandoned:
                    self._give_up(write, repr(exc))
                    return
                continue
            except BaseException as exc:
                # drain() gave up, the event loop is closing, or a bug: no retry.
                self._give_up(write, _failure(exc))
                raise
            self._unwritten.discard(write)
            logger.warning("gateway.ledger_update_recovered", **write.log_fields(), retries=retry + 1)
            break
        if then is not None:
            await then()

    def _give_up(self, write: _RowWrite, error: str) -> None:
        """Log, once, a write that will not land, with what the row should hold."""
        if write in self._unwritten:
            self._unwritten.discard(write)
            logger.critical("gateway.ledger_update_failed", **write.log_fields(), error=error)

    async def _write_row(self, write: _RowWrite) -> None:
        if write.usage is not None:
            await self._ledger.settle(write.hold, write.usage, write.cost)
        elif write.state is LedgerState.ESTIMATED:
            await self._ledger.mark_estimated(write.hold)
        else:
            await self._ledger.release(write.hold)

    def _spawn(self, work: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
        """Run ``work`` as its own task, held until it finishes."""
        task = asyncio.ensure_future(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _run_to_end(self, work: Coroutine[Any, Any, _T]) -> _T:
        """Run money bookkeeping that cancelling the caller cannot interrupt.

        A cancelled caller stops waiting; the work goes on and its failure is logged.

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
        """Stop taking calls, and wait for the calls in flight and their bookkeeping.

        Call before closing the pool; on timeout, retries stop and unwritten rows are logged.

        Args:
            timeout_s: Longest wait.

        Returns:
            ``True`` when nothing is left pending.
        """
        self._closing = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            pending = {task for task in self._background if not task.done()}
            if not pending and not self._attempts_open:
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            if pending:
                await asyncio.wait(pending, timeout=remaining)
            else:
                await asyncio.sleep(min(_DRAIN_POLL_S, remaining))
        self._abandoned = True
        logger.critical(
            "gateway.ledger_updates_abandoned", pending=len(pending), calls_in_flight=self._attempts_open
        )
        # Log every unwritten row now; nothing writes it once the pool closes.
        for write in list(self._unwritten):
            self._give_up(write, "drain gave up")
        for retry in list(self._retries):
            retry.cancel()
        return False

    async def _call_provider(
        self, provider: Provider, request: ProviderRequest, breaker: CircuitBreaker, permit: Permit
    ) -> ProviderResponse:
        try:
            async with asyncio.timeout(request.timeout_s + _TIMEOUT_GRACE_S):
                response = _checked_reply(provider, await provider.complete(request))
        except TimeoutError as exc:
            # Provider ignored its timeout: treat it as a provider timeout.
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
        """Budget alerts, then the spend-cap evaluation; a failing alert never skips it."""
        if self._budgets is not None:
            try:
                await self._budgets.check(prepared.request.tier, self._clock.now())
            except Exception as exc:  # noqa: BLE001 - an alert must never break accounting
                logger.error("gateway.budget_check_failed", tier=prepared.request.tier, error=repr(exc))
        try:
            await self._spend_cap.evaluate()
        except DB_ERRORS as exc:
            if self._closing:
                # Shutting down: the ledger still holds the cap; don't stop every worker.
                logger.critical("gateway.spend_evaluation_skipped_closing", error=repr(exc))
                return
            logger.critical("gateway.spend_evaluation_failed", error=repr(exc))
            await self._spend_cap.engage(reason="spend cap could not be evaluated", actor="gateway")


def _failure(exc: BaseException) -> str:
    return "cancelled" if isinstance(exc, asyncio.CancelledError) else repr(exc)


def _log_abandoned_failure(task: asyncio.Task[Any]) -> None:
    """Log the failure of bookkeeping whose caller was cancelled before it finished."""
    if not task.cancelled() and task.exception() is not None:
        logger.critical("gateway.background_update_failed", error=repr(task.exception()))
