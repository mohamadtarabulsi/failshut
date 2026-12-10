"""Builds a full gateway over real Postgres and Redis with fake providers, for tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

import redis.asyncio as aioredis

from failclosed.core.clock import ManualClock
from failclosed.core.db import ConnectionSource
from failclosed.core.redis_atomic import CappedCounter
from failclosed.llm.budgets import BudgetAlert, BudgetMonitor
from failclosed.llm.cache_guard import StaticBlockRegistry
from failclosed.llm.circuit_breaker import BreakerConfig, BreakerRegistry
from failclosed.llm.daily_cap import DailyCap
from failclosed.llm.errors import HEALTH_NEUTRAL_ERRORS
from failclosed.llm.gateway import Gateway
from failclosed.llm.ledger import CostLedger
from failclosed.llm.pricing import ModelPrice
from failclosed.llm.providers.fake import FakeProvider
from failclosed.llm.router import ModelSpec, TierRouter
from failclosed.llm.spend_cap import SpendCapGuard
from failclosed.llm.types import LLMRequest, Message

PRICE = ModelPrice(
    input_per_mtok=Decimal("3"),
    output_per_mtok=Decimal("15"),
    cache_read_per_mtok=Decimal("0.3"),
    cache_write_per_mtok=Decimal("3.75"),
)
CHEAP = ModelPrice(
    input_per_mtok=Decimal("0.25"),
    output_per_mtok=Decimal("1.25"),
    cache_read_per_mtok=Decimal("0.03"),
    cache_write_per_mtok=Decimal("0.3"),
)


@dataclass
class Stack:
    gateway: Gateway
    primary: FakeProvider
    backup: FakeProvider
    breakers: BreakerRegistry
    daily_cap: DailyCap
    spend_cap: SpendCapGuard
    ledger: CostLedger
    clock: ManualClock
    alerts: list[BudgetAlert] = field(default_factory=list)


def build_stack(
    db: ConnectionSource,
    redis: aioredis.Redis,
    key_prefix: str,
    clock: ManualClock,
    *,
    monthly_cap: str = "100",
    daily_caps: dict[str, str] | None = None,
    ledger_db: ConnectionSource | None = None,
    provider_timeout_s: float = 0.2,
    primary_price: ModelPrice = PRICE,
    statement_timeout_s: float = 5,
) -> Stack:
    primary = FakeProvider("primary")
    backup = FakeProvider("backup")
    blocks = StaticBlockRegistry()
    blocks.declare("policy", "You are a careful assistant. Answer only from the supplied material.")
    router = TierRouter(
        {"standard": ["model-a", "model-b"], "solo": ["model-a"]},
        [
            ModelSpec(name="model-a", provider="primary", price=primary_price),
            ModelSpec(name="model-b", provider="backup", price=CHEAP),
        ],
    )
    breakers = BreakerRegistry(
        BreakerConfig(
            failure_threshold=3, window_s=60, cooldown_s=30, ignored_exceptions=HEALTH_NEUTRAL_ERRORS
        ),
        clock=clock,
    )
    caps = daily_caps or {"primary": "10", "backup": "10"}
    ledger = CostLedger(ledger_db or db, timeout_s=statement_timeout_s)
    daily_cap = DailyCap(
        CappedCounter(redis, ttl_s=2 * 86_400),
        caps_usd={name: Decimal(value) for name, value in caps.items()},
        key_prefix=key_prefix,
        clock=clock,
        ledger=ledger,
    )
    spend_cap = SpendCapGuard(
        db,
        redis,
        CostLedger(db, timeout_s=5),
        monthly_cap_usd=Decimal(monthly_cap),
        timeout_s=5,
        key_prefix=key_prefix,
        clock=clock,
    )
    alerts: list[BudgetAlert] = []
    budgets = BudgetMonitor(
        db,
        CostLedger(db, timeout_s=5),
        budgets_usd={"standard": Decimal("1")},
        timeout_s=5,
        sink=alerts.append,
    )
    gateway = Gateway(
        providers={"primary": primary, "backup": backup},
        router=router,
        breakers=breakers,
        daily_cap=daily_cap,
        spend_cap=spend_cap,
        ledger=ledger,
        static_blocks=blocks,
        provider_timeout_s=provider_timeout_s,
        budgets=budgets,
        clock=clock,
    )
    return Stack(gateway, primary, backup, breakers, daily_cap, spend_cap, ledger, clock, alerts)


def ask(
    text: str = "Summarise the passage.", *, tier: str = "standard", max_output_tokens: int = 200
) -> LLMRequest:
    return LLMRequest(
        tier=tier,
        static_blocks=("policy",),
        messages=(Message(role="user", content=text),),
        max_output_tokens=max_output_tokens,
    )
