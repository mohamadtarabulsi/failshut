"""A gateway over two scriptable providers, for the demo and the gateway service.

Prices and caps are illustrative, not production.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import redis.asyncio as aioredis

from failclosed.core.clock import Clock
from failclosed.core.db import ConnectionSource
from failclosed.core.redis_atomic import CappedCounter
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

LARGE = ModelPrice(
    input_per_mtok=Decimal("3"),
    output_per_mtok=Decimal("15"),
    cache_read_per_mtok=Decimal("0.3"),
    cache_write_per_mtok=Decimal("3.75"),
)
SMALL = ModelPrice(
    input_per_mtok=Decimal("0.25"),
    output_per_mtok=Decimal("1.25"),
    cache_read_per_mtok=Decimal("0.03"),
    cache_write_per_mtok=Decimal("0.3"),
)
POLICY = "You are a careful assistant. Answer only from the supplied material."


@dataclass(frozen=True)
class DemoGateway:
    """A gateway and the fakes behind it, so a scenario can script outages."""

    gateway: Gateway
    provider_a: FakeProvider
    provider_b: FakeProvider
    breakers: BreakerRegistry


@dataclass(frozen=True)
class Limits:
    """Illustrative limits, not production."""

    monthly_cap_usd: Decimal = Decimal("500")
    daily_cap_usd: Decimal = Decimal("25")
    breaker_failures: int = 3
    provider_timeout_s: float = 5.0


def build_gateway(
    db: ConnectionSource,
    redis: aioredis.Redis,
    *,
    key_prefix: str,
    clock: Clock,
    limits: Limits | None = None,
) -> DemoGateway:
    """Wire a full gateway: two providers, one fallback tier, every rail on.

    Args:
        db: Postgres source (ledger, spend flag, breaker transitions).
        redis: Redis client (daily caps, spend flag).
        key_prefix: Redis namespace.
        clock: Time source.
        limits: Illustrative limits.

    Returns:
        The gateway and its fakes.
    """
    limits = limits or Limits()
    provider_a, provider_b = FakeProvider("provider-a"), FakeProvider("provider-b")
    blocks = StaticBlockRegistry()
    blocks.declare("policy", POLICY)
    router = TierRouter(
        {"standard": ["model-large", "model-small"]},
        [
            ModelSpec(name="model-large", provider="provider-a", price=LARGE),
            ModelSpec(name="model-small", provider="provider-b", price=SMALL),
        ],
    )
    breakers = BreakerRegistry(
        BreakerConfig(
            failure_threshold=limits.breaker_failures,
            window_s=60,
            cooldown_s=30,
            ignored_exceptions=HEALTH_NEUTRAL_ERRORS,
        ),
        clock=clock,
    )
    daily_cap = DailyCap(
        CappedCounter(redis, ttl_s=2 * 86_400),
        caps_usd={"provider-a": limits.daily_cap_usd, "provider-b": limits.daily_cap_usd},
        key_prefix=key_prefix,
        clock=clock,
    )
    spend_cap = SpendCapGuard(
        db,
        redis,
        CostLedger(db, timeout_s=5),
        monthly_cap_usd=limits.monthly_cap_usd,
        timeout_s=5,
        key_prefix=key_prefix,
        clock=clock,
    )
    gateway = Gateway(
        providers={"provider-a": provider_a, "provider-b": provider_b},
        router=router,
        breakers=breakers,
        daily_cap=daily_cap,
        spend_cap=spend_cap,
        ledger=CostLedger(db, timeout_s=5),
        static_blocks=blocks,
        provider_timeout_s=limits.provider_timeout_s,
        clock=clock,
    )
    return DemoGateway(gateway, provider_a, provider_b, breakers)


def ask(text: str = "Summarise the passage.", *, max_output_tokens: int = 200) -> LLMRequest:
    """A standard-tier request that uses the declared static block.

    Args:
        text: User message.
        max_output_tokens: Output bound.

    Returns:
        The request.
    """
    return LLMRequest(
        tier="standard",
        static_blocks=("policy",),
        messages=(Message(role="user", content=text),),
        max_output_tokens=max_output_tokens,
    )
