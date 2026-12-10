"""Scenario 4: a naked short call is refused with its max loss shown; defined risk is allowed."""

from __future__ import annotations

from typing import Any

from demo.mcp_local import LocalServer, local_server
from demo.scenarios import CONFIRMATION, DemoContext, expect
from demo.seed import TENANT_A, TENANT_B, seed

TITLE = "Bounded loss: a naked short is refused, judged by fill side against the position"


async def _check(server: LocalServer, tenant: str, legs: list[dict[str, Any]], label: str) -> dict[str, Any]:
    async with server.client(tenant) as client:
        result = await client.call_tool("check_max_loss", {"legs": legs, "label": label})
    return dict(result.structured_content or {})


def _line(who: str, verdict: dict[str, Any]) -> str:
    outcome = "ALLOWED" if verdict["allowed"] else f"REFUSED {verdict['refusal']}"
    loss = verdict["max_loss_usd"]
    loss = loss if loss == "unbounded" else f"${loss}"
    return f"  {who:<48} {outcome:<26} max loss {loss:<10} [{verdict['structure'] or '-'}]"


async def run(ctx: DemoContext) -> None:
    """Run the scenario.

    Args:
        ctx: Demo infrastructure.
    """
    async with ctx.db.acquire() as conn:
        await seed(conn, timeout_s=5)
    async with local_server(
        ctx.db,
        ctx.redis,
        key_prefix=ctx.key_prefix,
        confirmation_phrase=CONFIRMATION,
        clock=ctx.clock,
        app_role=ctx.app_role,
    ) as server:
        market = server.market
        expiry = market.expiries()[0]
        spot = market.spot("ALFA")
        calls = sorted(s for s in market.chain("ALFA", expiry) if s[12] == "C" and int(s[13:]) / 1000 > spot)
        short, wing = calls[0], calls[2]
        premium = str(market.quote(short).bid)
        wing_ask = str(market.quote(wing).ask)
        ctx.out(f"ALFA spot {spot}; sell 1 {short} at {premium} (caller labels it 'covered_call')")
        sell = {"symbol": short, "side": "sell", "quantity": 1, "limit_price": premium}
        buy_wing = {"symbol": wing, "side": "buy", "quantity": 1, "limit_price": wing_ask}

        naked = await _check(server, TENANT_B, [sell], "covered_call")
        ctx.out(_line(f"{TENANT_B} (holds 50 BRVO, no ALFA)", naked))
        expect(
            naked["refusal"] == "naked_short_call" and naked["max_loss_usd"] == "unbounded",
            "naked is refused",
        )
        ctx.out(f"    {naked['detail']}")

        spread = await _check(server, TENANT_B, [sell, buy_wing], "credit_spread")
        ctx.out(_line(f"{TENANT_B} adds a long {wing[6:]} wing", spread))
        expect(spread["allowed"] and spread["structure"] == "credit_spread", "the wing bounds the loss")

        covered = await _check(server, TENANT_A, [sell], "covered_call")
        ctx.out(_line(f"{TENANT_A} (holds 100 ALFA)", covered))
        expect(covered["allowed"] and covered["structure"] == "covered_call", "own shares cover the call")
        limit = covered["max_loss_limit_usd"]
        ctx.out(f"  limit on the position an order leaves: ${limit} (illustrative, not production)")
