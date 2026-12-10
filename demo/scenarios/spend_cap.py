"""Scenario 2: a burst cannot pass the monthly cap; reaching it stops every client sharing it."""

from __future__ import annotations

import asyncio
from decimal import Decimal

from demo.llm_stack import ask, build_gateway, with_cap
from demo.scenarios import DemoContext, expect
from failclosed.llm.errors import GatewayRefusedError, SpendCapEngagedError
from failclosed.llm.ledger import CostLedger
from failclosed.llm.providers.fake import FakeReply
from failclosed.llm.types import GatewayResponse

TITLE = "Spend cap: a burst cannot pass the shared monthly cap, and reaching it stops every client"
CAP = Decimal("0.01")  # illustrative, not production
BURST = 10


def usd(amount: Decimal) -> str:
    """Format an amount without trailing zeros.

    Args:
        amount: Dollars.

    Returns:
        Plain decimal text.
    """
    return format(amount.normalize(), "f")


async def run(ctx: DemoContext) -> None:
    """Run the scenario.

    Args:
        ctx: Demo infrastructure.
    """
    limits = with_cap(CAP)
    client_a = build_gateway(ctx.db, ctx.redis, key_prefix=ctx.key_prefix, clock=ctx.clock, limits=limits)
    client_b = build_gateway(ctx.db, ctx.redis, key_prefix=ctx.key_prefix, clock=ctx.clock, limits=limits)
    ledger = CostLedger(ctx.db, timeout_s=5)
    client_a.provider_a.script("model-large", *[FakeReply(output_tokens=200, latency_s=0.05)] * 40)
    client_a.provider_b.script("model-small", *[FakeReply(output_tokens=200)] * 40)
    ctx.out(f"two gateway clients share one monthly cap of ${CAP}; each call reserves its worst case first")

    outcomes = await asyncio.gather(
        *(client_a.gateway.complete(ask()) for _ in range(BURST)), return_exceptions=True
    )
    served = [o for o in outcomes if isinstance(o, GatewayResponse)]
    refused = [o for o in outcomes if isinstance(o, GatewayRefusedError)]
    large = sum(1 for o in served if o.model == "model-large")
    spent = (await ledger.month_position(ctx.clock.now())).spent_usd
    ctx.out(
        f"  client A fires {BURST} requests at once: {large} on model-large, "
        f"{len(served) - large} fell back to model-small (no room left for model-large's worst case), "
        f"{len(refused)} refused; month ${usd(spent)}"
    )
    expect(len(served) + len(refused) == BURST and spent <= CAP, "a concurrent burst never passes the cap")

    refusal: SpendCapEngagedError | None = None
    for number in range(1, 40):
        try:
            response = await client_a.gateway.complete(ask())
        except SpendCapEngagedError as exc:
            refusal = exc
            break
        spent = (await ledger.month_position(ctx.clock.now())).spent_usd
        ctx.out(
            f"  client A request {number}: {response.model}, ${usd(response.cost_usd)} (month ${usd(spent)})"
        )
    reason = refusal.reason if refusal else "none"
    ctx.out(f"  client A next request: REFUSED ({reason}): no model fits under the cap; flag engaged")
    expect(refusal is not None and spent <= CAP, "reaching the cap engages the flag; spend never passed it")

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
    ctx.out(
        "  the flag never clears on its own (not even at month rollover): "
        "an operator clears it with failclosed-spend-cap"
    )
