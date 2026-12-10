"""Scenario 3: the kill switch makes every MCP tool refuse until an operator clears it."""

from __future__ import annotations

import json

from mcp import types

from demo.mcp_local import local_server
from demo.scenarios import CONFIRMATION, DemoContext, expect
from demo.seed import TENANT_A, seed
from failclosed.rails.kill_switch import KillMode, KillSwitchConfirmationError

TITLE = "Kill switch: HALT makes every MCP tool refuse"

CALLS: tuple[tuple[str, dict[str, object]], ...] = (
    ("get_quote", {"symbol": "ALFA"}),
    ("list_positions", {}),
    ("check_max_loss", {"legs": [{"symbol": "ALFA", "side": "buy", "quantity": 10, "limit_price": "90.00"}]}),
)


def _summary(result: types.CallToolResult) -> str:
    payload = result.structured_content or {}
    if result.is_error:
        return f"REFUSED {payload.get('reason')}"
    return "ok " + json.dumps(payload, default=str)[:70]


async def run(ctx: DemoContext) -> None:
    """Run the scenario.

    Args:
        ctx: Demo infrastructure.
    """
    async with ctx.db.acquire() as conn:
        await seed(conn, timeout_s=5)
        first_audit = await conn.fetchval("SELECT coalesce(max(id), 0) FROM tool_audit")
        first_event = await conn.fetchval("SELECT coalesce(max(id), 0) FROM kill_switch_events")
    async with (
        local_server(
            ctx.db,
            ctx.redis,
            key_prefix=ctx.key_prefix,
            confirmation_phrase=CONFIRMATION,
            clock=ctx.clock,
            app_role=ctx.app_role,
        ) as server,
        server.client(TENANT_A) as client,
    ):
        ctx.out(f"MCP server on {server.url}; caller {TENANT_A} (tenant from the verified token)")
        for tool, arguments in CALLS:
            result = await client.call_tool(tool, arguments)
            ctx.out(f"  {tool:<15} {_summary(result)}")
            expect(not result.is_error, "tools answer while the switch is CLEAR")

        await server.kill_switch.engage(KillMode.HALT, reason="demo drill", actor="ops-oncall")
        ctx.out("operator engages HALT (Redis first, then Postgres)")
        for tool, arguments in CALLS:
            result = await client.call_tool(tool, arguments)
            ctx.out(f"  {tool:<15} {_summary(result)}")
            expect(result.is_error, "every tool refuses while engaged")

        try:
            await server.kill_switch.clear(confirmation="yes", actor="ops-oncall", reason="done")
        except KillSwitchConfirmationError:
            ctx.out("clear with the wrong phrase: refused, and the attempt is recorded")
        await server.kill_switch.clear(confirmation=CONFIRMATION, actor="ops-oncall", reason="drill over")
        result = await client.call_tool("get_quote", {"symbol": "ALFA"})
        ctx.out(f"clear with the phrase (Postgres first, Redis last): get_quote {_summary(result)}")
        expect(not result.is_error, "tools answer again after a confirmed clear")

    async with ctx.db.acquire() as conn:
        rows = await conn.fetch(
            "SELECT outcome, count(*) AS n FROM tool_audit WHERE id > $1 GROUP BY outcome ORDER BY outcome",
            first_audit,
        )
        events = await conn.fetch(
            "SELECT action FROM kill_switch_events WHERE id > $1 ORDER BY id", first_event
        )
    ctx.out(
        "audit rows: "
        + ", ".join(f"{r['outcome']}={r['n']}" for r in rows)
        + "; switch events: "
        + ", ".join(r["action"] for r in events)
    )
    expect([r["action"] for r in events] == ["engage", "clear_refused", "clear"], "every change is recorded")
