"""Scenario 1: the primary provider goes down; the gateway falls back and the breaker opens."""

from __future__ import annotations

from demo.llm_stack import ask, build_gateway
from demo.scenarios import DemoContext, expect
from failclosed.llm.circuit_breaker import BreakerState
from failclosed.llm.errors import ProviderUnavailableError

TITLE = "Provider outage: fallback, then the breaker stops calling the dead provider"


async def run(ctx: DemoContext) -> None:
    """Run the scenario.

    Args:
        ctx: Demo infrastructure.
    """
    stack = build_gateway(ctx.db, ctx.redis, key_prefix=ctx.key_prefix, clock=ctx.clock)
    stack.provider_a.set_outage("model-large", ProviderUnavailableError("503 from provider-a"))
    ctx.out("provider-a returns 503 for model-large (the tier's first choice)")
    for number in range(1, 6):
        response = await stack.gateway.complete(ask())
        trail = " -> ".join(f"{model}: {outcome}" for model, outcome in response.attempts)
        ctx.out(f"  request {number}: {trail}   (cost ${response.cost_usd})")
        expect(response.model == "model-small", "every request is served by the fallback model")
    calls = len(stack.provider_a.calls_for("model-large"))
    state = stack.breakers.get("model-large").state
    ctx.out(f"  breaker model-large: {state.value}; provider-a was called {calls} times, then not at all")
    expect(state is BreakerState.OPEN and calls == 3, "the breaker opens after 3 failures in the window")

    stack.provider_a.set_outage("model-large", None)
    ctx.clock.advance(30)
    response = await stack.gateway.complete(ask())
    state = stack.breakers.get("model-large").state
    ctx.out(
        f"provider-a recovers; after the 30 s cooldown one probe goes through: {response.model}, "
        f"breaker {state.value}"
    )
    expect(response.model == "model-large" and state is BreakerState.CLOSED, "a successful probe closes it")
