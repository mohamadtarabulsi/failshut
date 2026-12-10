"""Transport and dispatch hardening: what a caller cannot do to the server, and what it never sees."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import httpx2
import pytest
import redis.asyncio as aioredis
from pydantic import BaseModel, ConfigDict

from failclosed.core.db import SingleConnectionSource
from failclosed.mcp import guard
from failclosed.mcp.tools import TOOLS, ToolDeps, ToolOutput, ToolSpec
from failclosed.rails.kill_switch import KillMode
from tests.mcp.harness import Harness, running_server, seed_tenants
from tests.mcp.test_mcp_server import initialize, post, structured

HEADERS = {"MCP-Protocol-Version": "2025-06-18"}
CANARY = "CANARY-7f3c"


@pytest.fixture
async def mcp(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> AsyncIterator[Harness]:
    async with running_server(db, redis, key_prefix) as harness:
        await seed_tenants(db_conn, harness.market)
        yield harness


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH"])
async def test_only_post_is_served(mcp: Harness, method: str) -> None:
    headers = {"Authorization": f"Bearer {mcp.token()}", "Accept": "text/event-stream"}
    async with httpx2.AsyncClient(timeout=5) as http:
        response = await http.request(method, mcp.url, headers=headers)
    assert response.status_code == 405
    assert response.headers["allow"] == "POST"


async def test_get_opens_no_standing_stream(mcp: Harness) -> None:
    headers = {"Authorization": f"Bearer {mcp.token()}", "Accept": "text/event-stream"}
    async with (
        httpx2.AsyncClient(timeout=5) as http,
        asyncio.timeout(5),
        http.stream("GET", mcp.url, headers=headers) as response,
    ):
        body = await response.aread()  # returns: the response ends instead of streaming
    assert response.status_code == 405
    assert json.loads(body)["error"] == "method_not_allowed"


@pytest.mark.parametrize(
    "body",
    [
        b'{"jsonrpc": "2.0", "id": ' + b"9" * 5000 + b', "method": "ping"}',
        b"[" * 16_000,  # under the cap, deeper than the parser's stack
        b"\xff\xfe",
    ],
    ids=["huge-integer", "deep-nesting", "not-utf8"],
)
async def test_bodies_the_parser_cannot_take_are_400_not_500(mcp: Harness, body: bytes) -> None:
    big = await post(mcp, body, mcp.token(), headers={"Content-Length": str(len(body))})
    assert big.status_code in {400, 413}
    if big.status_code == 400:
        assert big.json()["error"] == "parse_error"


@pytest.mark.parametrize(
    "message",
    [
        {"id": 1, "method": "tools/list"},  # no jsonrpc
        {"jsonrpc": "1.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 1, "result": {}},  # a response: this server asks clients nothing
        {"jsonrpc": "2.0", "id": True, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": None, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 1.5, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": "x" * 129, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": f"{CANARY}"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [CANARY]},
    ],
)
async def test_malformed_envelopes_are_refused_without_echo(mcp: Harness, message: dict[str, Any]) -> None:
    response = await post(mcp, message, mcp.token(), headers=HEADERS)
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert CANARY not in response.text


async def test_a_method_not_served_gets_a_fixed_json_rpc_error(mcp: Harness) -> None:
    request = {"jsonrpc": "2.0", "id": 9, "method": f"resources/{CANARY}", "params": {}}
    response = await post(mcp, request, mcp.token(), headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {
        "jsonrpc": "2.0",
        "id": 9,
        "error": {"code": -32601, "message": "Method not found"},
    }
    notification = {"jsonrpc": "2.0", "method": f"notifications/{CANARY}"}
    quiet = await post(mcp, notification, mcp.token(), headers=HEADERS)
    assert (quiet.status_code, quiet.content) == (202, b"")


async def test_errors_from_the_mcp_app_never_echo_the_input(mcp: Harness) -> None:
    for params in ({"name": 5, "arguments": {CANARY: 1}}, {"name": CANARY, "arguments": CANARY}):
        message = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params}
        response = await post(mcp, message, mcp.token(), headers=HEADERS)
        assert CANARY not in response.text, response.text
        assert "pydantic" not in response.text
    refused = await post(mcp, initialize(), mcp.token(), headers={"Accept": "text/html"})
    assert refused.status_code == 406
    assert (
        refused.json()["error"]["message"] == "the client must accept application/json and text/event-stream"
    )


async def test_an_error_body_from_the_mcp_app_is_replaced_whole() -> None:
    sent: list[dict[str, Any]] = []

    async def send(message: Any) -> None:
        sent.append(dict(message))

    start = {
        "type": "http.response.start",
        "status": 400,
        "headers": [(b"content-type", b"text/plain"), (b"content-length", b"99"), (b"x-kept", b"1")],
    }
    wrapped = guard._fixed_errors(send)
    await wrapped(start)
    await wrapped({"type": "http.response.body", "body": f"bad input {CANARY}".encode(), "more_body": True})
    await wrapped({"type": "http.response.body", "body": b"", "more_body": False})
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    headers = dict(sent[0]["headers"])
    assert CANARY.encode() not in body
    assert json.loads(body)["error"]["message"] == "invalid request"
    assert (headers[b"content-length"], headers[b"x-kept"]) == (str(len(body)).encode(), b"1")
    assert headers[b"content-type"] == b"application/json"
    passed: list[dict[str, Any]] = []

    async def keep(message: Any) -> None:
        passed.append(dict(message))

    ok = guard._fixed_errors(keep)
    await ok({"type": "http.response.start", "status": 200, "headers": []})
    await ok({"type": "http.response.body", "body": b"result", "more_body": False})
    assert passed[1]["body"] == b"result"


async def test_initialize_and_a_real_client_still_work(mcp: Harness) -> None:
    response = await post(mcp, initialize(), mcp.token())
    assert response.status_code == 200
    async with mcp.client() as client:
        result = await client.call_tool("get_quote", {"symbol": "ALFA"})
    assert not result.is_error


class EmptyParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _spec(name: str, handler: Any) -> ToolSpec:
    return ToolSpec(name=name, description=name, scope="quotes:read", params=EmptyParams, handler=handler)


async def test_an_unexpected_error_is_a_fixed_refusal_and_audited(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> None:
    async def explode(args: BaseModel, deps: ToolDeps) -> ToolOutput:
        raise RuntimeError(f"internal detail {CANARY}")

    before = await db_conn.fetchval("SELECT coalesce(max(id), 0) FROM tool_audit")
    tools = (*TOOLS, _spec("explode", explode))
    async with running_server(db, redis, key_prefix, tools=tools) as harness, harness.client() as client:
        result = await client.call_tool("explode", {})
    assert result.is_error
    assert structured(result)["reason"] == "internal_error"
    assert CANARY not in json.dumps(structured(result))
    rows = await db_conn.fetch("SELECT tool, outcome, reason FROM tool_audit WHERE id > $1", before)
    assert [tuple(r) for r in rows] == [("explode", "error", "RuntimeError")]


async def test_a_switch_engaged_while_a_tool_runs_stops_its_result(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(args: BaseModel, deps: ToolDeps) -> ToolOutput:
        started.set()
        await release.wait()
        return ToolOutput({"secret": CANARY}, note="slow")

    tools = (*TOOLS, _spec("slow", slow))
    async with running_server(db, redis, key_prefix, tools=tools) as harness, harness.client() as client:
        pending = asyncio.create_task(client.call_tool("slow", {}))
        await asyncio.wait_for(started.wait(), timeout=5)
        await harness.kill_switch.engage(KillMode.HALT, reason="drill", actor="ops")
        release.set()
        result = await asyncio.wait_for(pending, timeout=5)
    assert result.is_error
    assert structured(result)["reason"] == "kill_switch_halt"
    assert CANARY not in json.dumps(structured(result))


async def test_reads_refuse_when_row_level_security_does_not_apply(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> None:
    # A stand-in role with BYPASSRLS, made inside the test's own transaction (rolled back),
    # plays a same-named role made elsewhere or altered after the migration.
    await db_conn.execute("CREATE ROLE fc_test_bypass NOLOGIN BYPASSRLS")
    await db_conn.execute("GRANT SELECT ON tenant_accounts, tenant_positions TO fc_test_bypass")
    await db_conn.execute("GRANT fc_test_bypass TO CURRENT_USER")
    async with running_server(db, redis, key_prefix, app_role="fc_test_bypass") as harness:
        await seed_tenants(db_conn, harness.market)
        async with harness.client() as client:
            result = await client.call_tool("list_positions", {})
    assert result.is_error
    assert structured(result)["reason"] == "storage_unavailable"
