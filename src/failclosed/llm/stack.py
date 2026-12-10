"""Wire a gateway from your providers, models and tiers, with every rail on.

:func:`build_gateway` takes connections you already have. :func:`create_gateway` opens
them from settings and owns them, for a service::

    service = await create_gateway(
        Settings.from_env(),
        providers=[MyProvider()],
        models=[ModelSpec(name="my-model", provider="my-provider", price=MY_PRICE)],
        tiers={"standard": ["my-model"]},
    )
    try:
        response = await service.gateway.complete(request)
    finally:
        await service.aclose()

A provider is anything with a ``name`` and an async ``complete`` (see
:class:`~failclosed.llm.providers.base.Provider`). A model names its provider and its
prices; a tier lists models in fallback order. Every limit is an example value:
illustrative, not production.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

import asyncpg
import redis.asyncio as aioredis

from failclosed.core.clock import Clock, SystemClock
from failclosed.core.db import ConnectionSource, PoolSource, create_pool
from failclosed.core.redis_atomic import CappedCounter
from failclosed.core.redis_client import make_redis
from failclosed.core.settings import Settings
from failclosed.llm.budgets import AlertSink, BudgetMonitor, log_alert
from failclosed.llm.cache_guard import StaticBlockRegistry
from failclosed.llm.circuit_breaker import BreakerConfig, BreakerRegistry, TransitionSink
from failclosed.llm.daily_cap import DailyCap
from failclosed.llm.errors import HEALTH_NEUTRAL_ERRORS
from failclosed.llm.gateway import Gateway
from failclosed.llm.ledger import CostLedger
from failclosed.llm.providers.base import Provider
from failclosed.llm.router import ModelSpec, TierRouter
from failclosed.llm.spend_cap import SpendCapGuard
from failclosed.llm.telemetry import BoundedTelemetrySink, TransitionWriter

# Daily-cap counters outlive their UTC day by a day, then expire.
DAILY_COUNTER_TTL_S = 2 * 86_400


@dataclass(frozen=True)
class GatewayLimits:
    """Every limit the gateway enforces. Illustrative, not production."""

    monthly_cap_usd: Decimal = Decimal("500")
    daily_cap_usd_per_provider: Decimal = Decimal("25")
    # Monthly budget per tier; alerts fire at 50/75/90/100 percent. Empty: no alerts.
    tier_budgets_usd: Mapping[str, Decimal] = field(default_factory=dict)
    breaker_failure_threshold: int = 5
    breaker_window_s: float = 60.0
    breaker_cooldown_s: float = 30.0
    provider_timeout_s: float = 30.0
    statement_timeout_s: float = 5.0

    @classmethod
    def from_settings(cls, settings: Settings, *, tiers: Iterable[str] = ()) -> GatewayLimits:
        """Read the limits from settings.

        Args:
            settings: Process settings (``FAILCLOSED_*``).
            tiers: Tiers that get ``tier_monthly_budget_usd`` as their monthly budget.

        Returns:
            The limits.
        """
        return cls(
            monthly_cap_usd=settings.global_monthly_cap_usd,
            daily_cap_usd_per_provider=settings.daily_cap_usd_per_provider,
            tier_budgets_usd=dict.fromkeys(tiers, settings.tier_monthly_budget_usd),
            breaker_failure_threshold=settings.breaker_failure_threshold,
            breaker_window_s=settings.breaker_window_s,
            breaker_cooldown_s=settings.breaker_cooldown_s,
            provider_timeout_s=settings.provider_timeout_s,
            statement_timeout_s=settings.db_statement_timeout_s,
        )


@dataclass(frozen=True)
class GatewayStack:
    """The gateway and the parts an operator or a test may want to inspect."""

    gateway: Gateway
    breakers: BreakerRegistry
    spend_cap: SpendCapGuard
    ledger: CostLedger
    router: TierRouter


def build_gateway(
    db: ConnectionSource,
    redis: aioredis.Redis,
    *,
    providers: Sequence[Provider],
    models: Sequence[ModelSpec],
    tiers: Mapping[str, Sequence[str]],
    limits: GatewayLimits | None = None,
    static_blocks: StaticBlockRegistry | None = None,
    key_prefix: str = "failclosed",
    clock: Clock | None = None,
    transitions: TransitionSink | None = None,
    alert_sink: AlertSink = log_alert,
) -> GatewayStack:
    """Wire the full pipeline over connections you own.

    Args:
        db: Postgres source (ledger, spend flag, budget alerts).
        redis: Redis client with timeouts (daily caps, spend flag).
        providers: Your providers; names must be unique.
        models: Every routable model, each naming one of ``providers``.
        tiers: Tier name -> model names, most preferred first.
        limits: Caps, budgets and breaker tuning (illustrative defaults).
        static_blocks: Declared static prompt blocks; an empty registry if omitted.
        key_prefix: Redis key namespace shared by every process of one deployment.
        clock: Time source.
        transitions: Where breaker transitions go; dropped if omitted.
        alert_sink: Receives each budget alert once; a log line by default.

    Returns:
        The gateway and its parts.

    Raises:
        ValueError: Duplicate provider names, a model naming an unknown provider, an
            empty or unknown tier, or a budget for a tier that does not exist.
    """
    limits = limits or GatewayLimits()
    by_name: dict[str, Provider] = {}
    for provider in providers:
        if provider.name in by_name:
            raise ValueError(f"two providers are named {provider.name!r}")
        by_name[provider.name] = provider
    if not by_name:
        raise ValueError("at least one provider is required")
    unknown = sorted({spec.provider for spec in models} - by_name.keys())
    if unknown:
        raise ValueError(f"models name providers that were not given: {unknown}")
    stray = sorted(set(limits.tier_budgets_usd) - set(tiers))
    if stray:
        raise ValueError(f"budgets name tiers that do not exist: {stray}")
    router = TierRouter(tiers, models)
    clock = clock or SystemClock()
    timeout = limits.statement_timeout_s
    breakers = BreakerRegistry(
        BreakerConfig(
            failure_threshold=limits.breaker_failure_threshold,
            window_s=limits.breaker_window_s,
            cooldown_s=limits.breaker_cooldown_s,
            ignored_exceptions=HEALTH_NEUTRAL_ERRORS,
        ),
        clock=clock,
        sink=transitions,
    )
    ledger = CostLedger(db, timeout_s=timeout)
    spend_cap = SpendCapGuard(
        db,
        redis,
        ledger,
        monthly_cap_usd=limits.monthly_cap_usd,
        timeout_s=timeout,
        key_prefix=key_prefix,
        clock=clock,
    )
    budgets = (
        BudgetMonitor(db, ledger, budgets_usd=limits.tier_budgets_usd, timeout_s=timeout, sink=alert_sink)
        if limits.tier_budgets_usd
        else None
    )
    gateway = Gateway(
        providers=by_name,
        router=router,
        breakers=breakers,
        daily_cap=DailyCap(
            CappedCounter(redis, ttl_s=DAILY_COUNTER_TTL_S),
            caps_usd=dict.fromkeys(by_name, limits.daily_cap_usd_per_provider),
            key_prefix=key_prefix,
            clock=clock,
            ledger=ledger,
        ),
        spend_cap=spend_cap,
        ledger=ledger,
        static_blocks=static_blocks or StaticBlockRegistry(),
        provider_timeout_s=limits.provider_timeout_s,
        budgets=budgets,
        clock=clock,
    )
    return GatewayStack(gateway=gateway, breakers=breakers, spend_cap=spend_cap, ledger=ledger, router=router)


@dataclass
class GatewayService:
    """A gateway with the connections and the telemetry writer it owns."""

    stack: GatewayStack
    pool: asyncpg.Pool
    redis: aioredis.Redis
    telemetry: BoundedTelemetrySink

    @property
    def gateway(self) -> Gateway:
        """The gateway."""
        return self.stack.gateway

    async def aclose(self) -> None:
        """Drain the gateway, flush telemetry, then close Redis and Postgres.

        Draining refuses new calls and waits (up to 5 s) for the calls in flight and their
        ledger and counter updates, including those of callers cancelled a moment ago.
        """
        try:
            await self.stack.gateway.drain()
            await self.telemetry.aclose()
        finally:
            await _close(self.pool, self.redis)


async def _close(pool: asyncpg.Pool, redis: aioredis.Redis) -> None:
    try:
        await redis.aclose()
    finally:
        await pool.close()


async def create_gateway(
    settings: Settings,
    *,
    providers: Sequence[Provider],
    models: Sequence[ModelSpec],
    tiers: Mapping[str, Sequence[str]],
    static_blocks: StaticBlockRegistry | None = None,
    alert_sink: AlertSink = log_alert,
) -> GatewayService:
    """Open the connections named in settings and wire the gateway over them.

    Limits come from settings; every tier gets ``tier_monthly_budget_usd`` as its
    monthly budget, and breaker transitions are written to ``breaker_transitions``
    through a bounded queue that never blocks a call.

    Args:
        settings: Process settings (``FAILCLOSED_*``).
        providers: Your providers.
        models: Every routable model.
        tiers: Tier name -> model names, most preferred first.
        static_blocks: Declared static prompt blocks.
        alert_sink: Receives each budget alert once.

    Returns:
        The service; close it on shutdown.

    Raises:
        MissingSettingError: The database or Redis URL is not set.
    """
    settings.require("database_url", "redis_url")
    # The Redis client first: it connects lazily, so a malformed URL fails here, before a pool is open.
    redis = make_redis(
        settings.redis_url,
        socket_timeout_s=settings.redis_socket_timeout_s,
        connect_timeout_s=settings.redis_connect_timeout_s,
    )
    try:
        pool = await create_pool(
            settings.database_url,
            connect_timeout_s=settings.db_connect_timeout_s,
            statement_timeout_s=settings.db_statement_timeout_s,
        )
    except BaseException:
        await redis.aclose()
        raise
    try:
        db = PoolSource(pool, acquire_timeout_s=settings.db_acquire_timeout_s)
        telemetry = BoundedTelemetrySink(
            TransitionWriter(db, timeout_s=settings.db_statement_timeout_s),
            maxsize=settings.breaker_telemetry_queue,
            write_timeout_s=settings.db_statement_timeout_s,
        )
        stack = build_gateway(
            db,
            redis,
            providers=providers,
            models=models,
            tiers=tiers,
            limits=GatewayLimits.from_settings(settings, tiers=tiers),
            static_blocks=static_blocks,
            key_prefix=settings.redis_key_prefix,
            transitions=telemetry,
            alert_sink=alert_sink,
        )
        telemetry.start()
    except BaseException:
        await _close(pool, redis)
        raise
    return GatewayService(stack=stack, pool=pool, redis=redis, telemetry=telemetry)
