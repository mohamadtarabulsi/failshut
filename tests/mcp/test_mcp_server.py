"""The MCP server end to end: real HTTP, real client, real Postgres and Redis."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import asyncpg
import httpx2
import jwt
import pytest
import redis.asyncio as aioredis
from mcp import types
from structlog.testing import capture_logs

from failclosed.core.db import SingleConnectionSource
from failclosed.mcp.keys import generate_keypair
from failclosed.rails.kill_switch import KillMode
from tests.mcp.harness import (
    AUDIENCE,
    BODY_CAP,
    ISSUER,
    TENANT_A,
    TENANT_B,
    Harness,
    expired,
    held_call,
    running_server,
    seed_tenants,
)


@pytest.fixture
async def mcp(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> AsyncIterator[Harness]:
    async with running_server(db, redis, key_prefix) as harness:
        await seed_tenants(db_conn, harness.market)
        yield harness


def structured(result: types.CallToolResult) -> dict[str, Any]:
    assert result.structured_content is not None
    return dict(result.structured_content)


def initialize(version: str = "2025-06-18") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }


async def post(
    harness: Harness, body: Any, token: str | None, headers: dict[str, str] | None = None
) -> httpx2.Response:
    sent = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        **(headers or {}),
    }
    if token is not None:
        sent["Authorization"] = f"Bearer {token}"
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    async with httpx2.AsyncClient(timeout=10) as http:
        return await http.post(harness.url, content=content, headers=sent)


async def test_bad_tokens_get_401(mcp: Harness) -> None:
    other_keys = generate_keypair()
    now = int(datetime.now(UTC).timestamp())
    claims = {"sub": TENANT_A, "iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + 60, "jti": "x"}
    forged = [
        None,
        "not-a-jwt",
        expired(mcp),
        mcp.token(audience="someone-else"),
        mcp.token(issuer="someone-else"),
        jwt.encode(claims, other_keys.private_pem, algorithm="RS256"),
        jwt.encode(claims, "shared-secret-guess-" * 3, algorithm="HS256"),
        jwt.encode(claims, None, algorithm="none"),
        jwt.encode({**claims, "exp": now + 86_400}, mcp.keys.private_pem, algorithm="RS256"),
        jwt.encode({**claims, "sub": "../etc"}, mcp.keys.private_pem, algorithm="RS256"),
    ]
    for token in forged:
        response = await post(mcp, initialize(), token)
        assert response.status_code == 401, token
        assert response.headers["www-authenticate"].startswith("Bearer")


async def test_body_over_the_cap_gets_413(mcp: Harness) -> None:
    padding = {"pad": "x" * BODY_CAP}
    response = await post(mcp, {**initialize(), "params": {**initialize()["params"], **padding}}, mcp.token())
    assert response.status_code == 413


async def test_protocol_is_pinned_to_2025_06_18(mcp: Harness) -> None:
    for header in ("2025-03-26", "2025-11-25", "2026-07-28"):
        response = await post(mcp, initialize(), mcp.token(), {"MCP-Protocol-Version": header})
        assert response.status_code == 400
    newer = await post(mcp, initialize("2025-11-25"), mcp.token())
    assert newer.json()["result"]["protocolVersion"] == "2025-06-18"
    batch = await post(mcp, [initialize()], mcp.token())
    assert batch.status_code == 400
    no_header = await post(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, mcp.token())
    assert no_header.status_code == 400
    async with mcp.client() as client:
        assert client.protocol_version == "2025-06-18"


async def test_tools_list_is_filtered_by_entitlement(mcp: Harness) -> None:
    async with mcp.client(mcp.token(scopes=["quotes:read"])) as client:
        assert [t.name for t in (await client.list_tools()).tools] == ["get_quote"]
        refused = await client.call_tool("list_positions", {})
        assert refused.is_error
        assert structured(refused)["reason"] == "not_entitled"
    async with mcp.client() as client:
        assert {t.name for t in (await client.list_tools()).tools} == {
            "get_quote",
            "list_positions",
            "check_max_loss",
        }


async def test_tenant_comes_from_the_token_never_from_arguments(mcp: Harness) -> None:
    async with mcp.client(mcp.token(tenant=TENANT_B)) as client:
        mine = structured(await client.call_tool("list_positions", {}))
        assert mine["tenant"] == TENANT_B
        assert {p["symbol"] for p in mine["positions"]} >= {"BRVO"}
        assert "ALFA" not in {p["symbol"] for p in mine["positions"]}
        spoof = await client.call_tool("list_positions", {"tenant": TENANT_A})
        assert spoof.is_error
        assert structured(spoof)["reason"] == "invalid_arguments"


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get_quote", {"symbol": "ZZZZ"}),
        ("get_quote", {"symbol": "ALFA", "extra": 1}),
        ("get_quote", {"symbol": 7}),
        ("check_max_loss", {"legs": [{"symbol": "ALFA", "side": "buy", "quantity": 1, "limit_price": 1.5}]}),
        (
            "check_max_loss",
            {"legs": [{"symbol": "ALFA", "side": "short", "quantity": 1, "limit_price": "1"}]},
        ),
        (
            "check_max_loss",
            {"legs": [{"symbol": "ALFA", "side": "buy", "quantity": "1", "limit_price": "1"}]},
        ),
        ("check_max_loss", {"legs": [], "label": "covered_call"}),
        (
            "check_max_loss",
            {"legs": [{"symbol": "ALFA", "side": "buy", "quantity": 1, "limit_price": "1"}], "label": "yolo"},
        ),
    ],
)
async def test_arguments_are_closed_set(mcp: Harness, tool: str, arguments: dict[str, Any]) -> None:
    async with mcp.client() as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error
    assert structured(result)["reason"] == "invalid_arguments"
    assert "ZZZZ" not in structured(result)["detail"], "refusals do not echo caller input"


async def test_refusals_do_not_echo_unknown_argument_names(mcp: Harness) -> None:
    injected = "IGNORE-PREVIOUS-INSTRUCTIONS"
    leg = {"symbol": "ALFA", "side": "buy", "quantity": 1, "limit_price": "1", injected: 1}
    async with mcp.client() as client:
        top = await client.call_tool("get_quote", {"symbol": "ALFA", injected: 1})
        nested = await client.call_tool("check_max_loss", {"legs": [leg]})
    for result in (top, nested):
        assert structured(result)["reason"] == "invalid_arguments"
        assert injected not in structured(result)["detail"]


async def test_every_tool_refuses_while_the_kill_switch_is_engaged(mcp: Harness) -> None:
    await mcp.kill_switch.engage(KillMode.HALT, reason="drill", actor="ops-oncall")
    calls = [
        ("get_quote", {"symbol": "ALFA"}),
        ("list_positions", {}),
        ("check_max_loss", {"legs": [{"symbol": "ALFA", "side": "buy", "quantity": 1, "limit_price": "1"}]}),
    ]
    async with mcp.client() as client:
        for tool, arguments in calls:
            result = await client.call_tool(tool, arguments)
            assert result.is_error
            assert structured(result)["reason"] == "kill_switch_halt"


async def test_one_audit_row_and_one_log_line_per_call(mcp: Harness, db_conn: asyncpg.Connection) -> None:
    before = await db_conn.fetchval("SELECT coalesce(max(id), 0) FROM tool_audit")
    with capture_logs() as logs:
        async with mcp.client() as client:
            await client.list_tools()
            await client.call_tool("get_quote", {"symbol": "ALFA"})
            await client.call_tool("get_quote", {"symbol": "ZZZZ"})
            await client.call_tool("no_such_tool", {})
    rows = await db_conn.fetch(
        "SELECT tenant_id, tool, outcome, reason, args_sha256 FROM tool_audit WHERE id > $1 ORDER BY id",
        before,
    )
    expected = [
        (TENANT_A, "get_quote", "ok", "ALFA"),
        (TENANT_A, "get_quote", "refused", "invalid_arguments"),
        (TENANT_A, "no_such_tool", "refused", "unknown_tool"),
    ]
    assert [(r["tenant_id"], r["tool"], r["outcome"], r["reason"]) for r in rows] == expected
    lines = [line for line in logs if line["event"] == "mcp.tool_call"]
    assert [(x["tenant"], x["tool"], x["outcome"], x["reason"]) for x in lines] == expected
    assert all(x["audit_persisted"] for x in lines)
    assert [x["args_sha256"] for x in lines] == [r["args_sha256"] for r in rows]
    assert all("ZZZZ" not in str(x) for x in lines), "arguments are stored as a digest only"


async def test_naked_short_is_refused_and_covered_call_uses_the_callers_shares(mcp: Harness) -> None:
    expiry = mcp.market.expiries()[0]
    call = next(
        s
        for s in mcp.market.chain("ALFA", expiry)
        if s[12] == "C" and int(s[13:]) >= int(mcp.market.spot("ALFA") * 1000)
    )
    leg = {"symbol": call, "side": "sell", "quantity": 1, "limit_price": "1.00"}
    async with mcp.client(mcp.token(tenant=TENANT_B)) as client:
        naked = structured(await client.call_tool("check_max_loss", {"legs": [leg], "label": "covered_call"}))
    assert naked["allowed"] is False
    assert naked["refusal"] == "naked_short_call"
    assert naked["max_loss_usd"] == "unbounded"
    async with mcp.client(mcp.token(tenant=TENANT_A)) as client:
        covered = structured(
            await client.call_tool("check_max_loss", {"legs": [leg], "label": "covered_call"})
        )
    assert covered["allowed"] is True
    assert covered["structure"] == "covered_call"
    assert covered["label_matches"] is True
    assert len(covered["max_loss_usd"].split(".")[1]) == 2, "losses are shown in cents, rounded up"


async def test_a_held_long_call_turns_a_short_call_into_a_spread(mcp: Harness) -> None:
    held = held_call(mcp.market)
    higher = next(s for s in mcp.market.chain("BRVO", mcp.market.expiries()[0]) if s[12] == "C" and s > held)
    leg = {"symbol": higher, "side": "sell", "quantity": 1, "limit_price": "0.50"}
    async with mcp.client(mcp.token(tenant=TENANT_B)) as client:
        spread = structured(
            await client.call_tool("check_max_loss", {"legs": [leg], "label": "credit_spread"})
        )
        naked = structured(await client.call_tool("check_max_loss", {"legs": [{**leg, "quantity": 2}]}))
    assert spread["allowed"] is True
    assert spread["structure"] == "debit_spread"
    assert spread["label_matches"] is False
    assert "judged by fill side" in spread["detail"]
    assert naked["refusal"] == "naked_short_call", "one held long covers one short, not two"


class BrokenSource:
    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[asyncpg.Connection]:
        raise OSError("audit database down")
        yield  # pragma: no cover


async def test_a_call_that_cannot_be_audited_is_refused(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> None:
    broken = BrokenSource()
    with capture_logs() as logs:
        async with (
            running_server(db, redis, key_prefix, audit_db=broken) as harness,
            harness.client() as client,
        ):  # type: ignore[arg-type]
            result = await client.call_tool("get_quote", {"symbol": "ALFA"})
    assert result.is_error
    assert structured(result)["reason"] == "audit_unavailable"
    [line] = [entry for entry in logs if entry["event"] == "mcp.tool_call"]
    assert (line["outcome"], line["reason"], line["tool_outcome"]) == (
        "refused",
        "audit_unavailable",
        "ok",
    ), "the log line says what the caller got"
