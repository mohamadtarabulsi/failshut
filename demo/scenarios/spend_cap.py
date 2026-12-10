"""Scenario 2: a burst crosses the monthly spend cap; every client sharing the cap refuses."""

from __future__ import annotations

from decimal import Decimal

from demo.llm_stack import Limits, ask, build_gateway
from demo.scenarios import DemoContext, expect
from failclosed.llm.errors import SpendCapEngagedError
from failclosed.llm.providers.fake import FakeReply

TITLE = "Spend cap: a burst trips the shared cap and every client refuses"
CAP = Decimal("0.01")  # illustrative, not production


async def run(ctx: DemoContext) -> None:
    """Run the scenario.

    Args:
        ctx: Demo infrastructure.
    """
    limits = Limits(monthly_cap_usd=CAP)
    client_a = build_gateway(ctx.db, ctx.redis, key_prefix=ctx.key_prefix, clock=ctx.clock, limits=limits)
    client_b = build_gateway(ctx.db, ctx.redis, key_prefix=ctx.key_prefix, clock=ctx.clock, limits=limits)
    client_a.provider_a.script("model-large", *[FakeReply(output_tokens=200)] * 20)
    ctx.out(f"two gateway clients share one monthly cap of ${CAP} (Postgres ledger + Redis flag)")
    served, refusal, total = 0, None, Decimal(0)
    for _ in range(20):
        try:
            response = await client_a.gateway.complete(ask())
        except SpendCapEngagedError as exc:
            refusal = exc
            break
        served += 1
        total += response.cost_usd
        crossed = "  -> spend reached the cap: flag engaged" if total >= CAP else ""
        ctx.out(f"  client A request {served}: served, ${response.cost_usd} (month ${total}){crossed}")
    ctx.out(f"  client A request {served + 1}: REFUSED ({refusal.reason if refusal else 'none'})")
    expect(refusal is not None and served == 4, "the 5th request is refused once spend reaches the cap")
    try:
        await client_b.gateway.complete(ask())
        refused_b = False
    except SpendCapEngagedError:
        refused_b = True
    ctx.out(
        f"  client B first request: {'REFUSED' if refused_b else 'served'}; its providers were called "
        f"{len(client_b.provider_a.calls) + len(client_b.provider_b.calls)} times"
    )
    expect(
        refused_b and not client_b.provider_a.calls, "the flag stops other clients before any provider call"
    )
    ctx.out("  the flag never clears on its own (not even at month rollover): an operator clears it")
