"""The demo's gateway: the library's ``build_gateway`` over two scriptable providers.

Prices and caps are illustrative, not production.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

import redis.asyncio as aioredis

from failclosed.core.clock import Clock
from failclosed.core.db import ConnectionSource
from failclosed.llm.cache_guard import StaticBlockRegistry
from failclosed.llm.circuit_breaker import BreakerRegistry, TransitionSink
from failclosed.llm.gateway import Gateway
from failclosed.llm.pricing import ModelPrice
from failclosed.llm.providers.fake import FakeProvider
from failclosed.llm.router import ModelSpec
from failclosed.llm.spend_cap import SpendCapGuard
from failclosed.llm.stack import GatewayLimits
from failclosed.llm.stack import build_gateway as build_library_gateway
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
MODELS = (
    ModelSpec(name="model-large", provider="provider-a", price=LARGE),
    ModelSpec(name="model-small", provider="provider-b", price=SMALL),
)
TIERS = {"standard": ["model-large", "model-small"]}
# The demo trips its breaker after three failures (illustrative, not production).
DEMO_LIMITS = GatewayLimits(breaker_failure_threshold=3, provider_timeout_s=5.0)


@dataclass(frozen=True)
class DemoGateway:
    """A gateway and the fakes behind it, so a scenario can script outages."""

    gateway: Gateway
    provider_a: FakeProvider
    provider_b: FakeProvider
    breakers: BreakerRegistry
    spend_cap: SpendCapGuard


def demo_blocks() -> StaticBlockRegistry:
    """The demo's one declared static block.

    Returns:
        A registry holding the ``policy`` block.
    """
    blocks = StaticBlockRegistry()
    blocks.declare("policy", POLICY)
    return blocks


def build_gateway(
    db: ConnectionSource,
    redis: aioredis.Redis,
    *,
    key_prefix: str,
    clock: Clock | None = None,
    limits: GatewayLimits = DEMO_LIMITS,
    transitions: TransitionSink | None = None,
) -> DemoGateway:
    """Wire the full gateway over two fake providers, one fallback tier, every rail on.

    Args:
        db: Postgres source (ledger, spend flag).
        redis: Redis client (daily caps, spend flag).
        key_prefix: Redis namespace.
        clock: Time source.
        limits: Illustrative limits.
        transitions: Where breaker transitions go.

    Returns:
        The gateway and its fakes.
    """
    provider_a, provider_b = FakeProvider("provider-a"), FakeProvider("provider-b")
    stack = build_library_gateway(
        db,
        redis,
        providers=[provider_a, provider_b],
        models=MODELS,
        tiers=TIERS,
        limits=limits,
        static_blocks=demo_blocks(),
        key_prefix=key_prefix,
        clock=clock,
        transitions=transitions,
    )
    return DemoGateway(stack.gateway, provider_a, provider_b, stack.breakers, stack.spend_cap)


def with_cap(monthly_cap_usd: Decimal) -> GatewayLimits:
    """The demo limits with another monthly cap.

    Args:
        monthly_cap_usd: The cap.

    Returns:
        The limits.
    """
    return replace(DEMO_LIMITS, monthly_cap_usd=monthly_cap_usd)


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
