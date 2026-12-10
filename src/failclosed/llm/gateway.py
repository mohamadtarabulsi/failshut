"""The gateway: one fail-closed pipeline in front of every LLM call.

Order of gates for each call::

    spend flag (fast refusal, before any work)
    PII scrub of every message
    cache guard (prefix from declared static blocks only)
    for each model in the tier, most preferred first:
        circuit breaker  (open -> try next model)
        daily cap        (reserve worst case; exceeded -> try next model)
        spend flag       (re-checked: closes the race with a flag set mid-pipeline)
        provider call    (retryable failure -> try next model)
    ledger write, budget alerts, spend-cap evaluation

The spend flag is checked twice on purpose: first so a stopped system does no work at
all, and again just before money moves, so a flag set by another worker while this
request was being prepared still stops it.

If the ledger cannot be written, the spend flag is engaged: when spend can no longer be
accounted for, spending stops.

An attempt whose billing is unknown (a timeout, a cancellation while the call was in
flight, or a provider that broke its contract) keeps its daily reservation and is written
to the ledger at that worst-case cost, marked as estimated, before the error propagates.
Both counters can over-count; neither can miss a call that may have been billed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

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
    NoModelAvailableError,
    ProviderError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from failclosed.llm.ledger import CostLedger, LedgerEntry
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


@dataclass(frozen=True)
class _Prepared:
    request: LLMRequest
    messages: tuple[Message, ...]
    prefix: CachedPrefix
    redactions: int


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
            spend_cap: Global spend cap and flag.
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
        # Estimate writes that outlive a cancelled caller; held so they are not collected.
        self._background: set[asyncio.Task[None]] = set()

    async def complete(self, request: LLMRequest) -> GatewayResponse:
        """Run one call through the pipeline.

        Args:
            request: The caller's request.

        Returns:
            The response, with cost, prefix hash and the models tried.

        Raises:
            GatewayRefusedError: A gate refused (spend flag, cache guard, every model unavailable ...).
            ProviderError: A non-retryable provider failure (e.g. a malformed request).
        """
        await self._spend_cap.check()
        prepared = self._prepare(request)
        attempts: list[tuple[str, str]] = []
        for spec in self._router.models_for(request.tier):
            try:
                return await self._attempt(spec, prepared, attempts)
            except (BreakerOpenError, DailyCapReachedError) as exc:
                attempts.append((spec.name, exc.reason))
            except ProviderError as exc:
                attempts.append((spec.name, type(exc).__name__))
                if not exc.retryable:
                    raise
            logger.warning("gateway.fallback", tier=request.tier, model=spec.name, outcome=attempts[-1][1])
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
        return _Prepared(request=request, messages=tuple(messages), prefix=prefix, redactions=report.total)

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
        worst = worst_case_cost_usd(
            spec.price,
            input_tokens=input_token_bound(provider_request),
            max_output_tokens=provider_request.max_output_tokens,
        )
        breaker = self._breakers.get(spec.name)
        permit = breaker.acquire()
        try:
            reservation = await self._daily_cap.reserve(spec.provider, worst)
        except BaseException:
            breaker.release(permit)
            raise
        try:
            await self._spend_cap.check()
        except BaseException:
            breaker.release(permit)
            await self._daily_cap.release(reservation)
            raise
        try:
            response = await self._call_provider(provider, provider_request, breaker, permit, reservation)
        except ProviderError as exc:
            if exc.billing_ambiguous:
                await self._record(self._estimate(spec, prepared, provider_request, worst))
            raise
        except Exception:
            await self._record(self._estimate(spec, prepared, provider_request, worst))
            raise
        except asyncio.CancelledError:
            await self._record_while_cancelled(self._estimate(spec, prepared, provider_request, worst))
            raise
        attempts.append((spec.name, "ok"))
        return await self._settle_and_record(spec, prepared, response, reservation, attempts)

    def _estimate(
        self, spec: ModelSpec, prepared: _Prepared, request: ProviderRequest, worst: Decimal
    ) -> LedgerEntry:
        """A ledger row at the reserved worst case, for an attempt whose billing is unknown."""
        logger.warning(
            "gateway.billing_unknown",
            request_id=prepared.request.request_id,
            model=spec.name,
            recorded_usd=str(worst),
        )
        return LedgerEntry(
            request_id=prepared.request.request_id,
            provider=spec.provider,
            model=spec.name,
            tier=prepared.request.tier,
            usage=Usage(input_tokens=input_token_bound(request), output_tokens=request.max_output_tokens),
            cost_usd=worst,
            occurred_at=self._clock.now(),
            estimated=True,
        )

    async def _record_while_cancelled(self, entry: LedgerEntry) -> None:
        """Write ``entry`` even though the calling task is being cancelled.

        The write runs as its own task, so a second cancellation of the caller does not
        abandon it; a failure is logged by the task's callback, because the caller is
        already leaving with ``CancelledError``.
        """
        task = asyncio.ensure_future(self._record(entry))
        self._background.add(task)
        task.add_done_callback(self._estimate_written)
        await asyncio.wait({task})

    async def drain(self, *, timeout_s: float = 5.0) -> bool:
        """Wait for estimate writes that outlived their callers; call before closing the pool.

        Args:
            timeout_s: Longest wait.

        Returns:
            ``True`` when none is left pending.
        """
        pending = set(self._background)
        if pending:
            _, still = await asyncio.wait(pending, timeout=timeout_s)
            if still:
                logger.critical("gateway.estimate_writes_abandoned", pending=len(still))
                return False
        return True

    def _estimate_written(self, task: asyncio.Task[None]) -> None:
        self._background.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.critical("gateway.estimate_write_failed", error=repr(task.exception()))

    async def _call_provider(
        self,
        provider: Provider,
        request: ProviderRequest,
        breaker: CircuitBreaker,
        permit: Permit,
        reservation: Reservation,
    ) -> ProviderResponse:
        try:
            async with asyncio.timeout(request.timeout_s + _TIMEOUT_GRACE_S):
                response = await provider.complete(request)
        except TimeoutError as exc:
            # The provider ignored its own timeout; treat it exactly like a provider timeout.
            timeout = ProviderTimeoutError(f"{request.model} exceeded {request.timeout_s}s")
            breaker.record_failure(permit, timeout)
            raise timeout from exc
        except ProviderError as exc:
            breaker.record_failure(permit, exc)
            if not exc.billing_ambiguous:
                await self._daily_cap.release(reservation)
            raise
        except Exception as exc:
            # A provider broke its contract; count it as a failure and keep the reservation.
            breaker.record_failure(permit, exc)
            raise
        except BaseException:
            breaker.release(permit)
            raise
        breaker.record_success(permit)
        return response

    async def _settle_and_record(
        self,
        spec: ModelSpec,
        prepared: _Prepared,
        response: ProviderResponse,
        reservation: Reservation,
        attempts: list[tuple[str, str]],
    ) -> GatewayResponse:
        cost = cost_usd(spec.price, response.usage)
        await self._daily_cap.settle(reservation, cost)
        entry = LedgerEntry(
            request_id=prepared.request.request_id,
            provider=spec.provider,
            model=spec.name,
            tier=prepared.request.tier,
            usage=response.usage,
            cost_usd=cost,
            occurred_at=self._clock.now(),
        )
        await self._record(entry)
        return GatewayResponse(
            request_id=entry.request_id,
            tier=entry.tier,
            model=spec.name,
            provider=spec.provider,
            text=response.text,
            usage=response.usage,
            cost_usd=cost,
            prefix_sha256=prepared.prefix.sha256,
            pii_redactions=prepared.redactions,
            attempts=tuple(attempts),
        )

    async def _record(self, entry: LedgerEntry) -> None:
        try:
            await self._ledger.record(entry)
        except DB_ERRORS as exc:
            logger.critical("gateway.ledger_write_failed", request_id=entry.request_id, error=str(exc))
            await self._spend_cap.engage(reason="ledger write failed: spend is unaccounted", actor="gateway")
            return
        if self._budgets is not None:
            try:
                await self._budgets.check(entry.tier, entry.occurred_at)
            except DB_ERRORS as exc:
                logger.error("gateway.budget_check_failed", tier=entry.tier, error=str(exc))
        try:
            await self._spend_cap.evaluate()
        except DB_ERRORS as exc:
            logger.critical("gateway.spend_evaluation_failed", error=str(exc))
            await self._spend_cap.engage(reason="spend cap could not be evaluated", actor="gateway")
