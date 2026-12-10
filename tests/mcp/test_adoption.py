"""Using the MCP server in another project: own tools and scopes, IdP tokens, OAuth discovery."""

from __future__ import annotations

import asyncio
import json
import re
import socket
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import asyncpg
import httpx2
import jwt
import pytest
import redis.asyncio as aioredis
import uvicorn
from cryptography.hazmat.primitives import serialization
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from demo.synthetic_market import SyntheticMarket
from failclosed.core.db import ConnectionSource, SingleConnectionSource
from failclosed.core.settings import MissingSettingError, Settings
from failclosed.mcp.app import create_mcp_app
from failclosed.mcp.auth import JwksKeys, TokenVerifier
from failclosed.mcp.guard import GuardMiddleware, ProtectedResource
from failclosed.mcp.keys import KeyPair, generate_keypair
from failclosed.mcp.repository import TenantRepository
from failclosed.mcp.tenancy import current_tenant
from failclosed.mcp.tools import TOOLS, ToolDeps, ToolOutput, ToolSpec
from tests.conftest import REDIS_URL, backends
from tests.mcp.harness import AUDIENCE, BODY_CAP, ISSUER, TENANT_A, running_server, seed_tenants


def structured(result: Any) -> dict[str, Any]:
    assert result.structured_content is not None
    return dict(result.structured_content)


def sign(keys: KeyPair, claims: dict[str, Any], kid: str | None = None) -> str:
    now = int(datetime.now(UTC).timestamp())
    base = {"iss": ISSUER, "aud": AUDIENCE, "iat": now, "exp": now + 600}
    headers = {"kid": kid} if kid else None
    return jwt.encode({**base, **claims}, keys.private_pem, algorithm="RS256", headers=headers)


class WhoAmIParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def who_am_i(args: BaseModel, deps: ToolDeps) -> ToolOutput:
    return ToolOutput({"tenant": current_tenant()}, note="whoami")


WHO_AM_I = ToolSpec(
    name="who_am_i",
    description="Name the caller's account.",
    scope="account:read",
    params=WhoAmIParams,
    handler=who_am_i,
)


class AmountParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: str


async def echo_amount(args: BaseModel, deps: ToolDeps) -> ToolOutput:
    amount = Decimal(cast(AmountParams, args).amount)
    return ToolOutput(
        {"tenant": current_tenant(), "amount": amount, "nested": [{"fee": amount / 4}]}, note="amt"
    )


ECHO_AMOUNT = ToolSpec(
    name="echo_amount",
    description="Return an amount as the handler computed it.",
    scope="account:read",
    params=AmountParams,
    handler=echo_amount,
)


async def test_decimal_values_in_a_tool_payload_are_sent_as_plain_decimal_text(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str
) -> None:
    async with (
        running_server(db, redis, key_prefix, tools=[ECHO_AMOUNT]) as harness,
        harness.client(harness.token(scopes=["account:read"])) as client,
    ):
        result = await client.call_tool("echo_amount", {"amount": "5E+1"})
        assert structured(result) == {"tenant": TENANT_A, "amount": "50", "nested": [{"fee": "12.5"}]}
        assert json.loads(result.content[0].text) == structured(result)  # type: ignore[union-attr]
        refused = await client.call_tool("echo_amount", {"amount": "NaN"})
        assert structured(refused)["reason"] == "internal_error", "a NaN has no JSON form: the call fails"


async def test_a_project_adds_its_own_tool_and_scope(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> None:
    async with running_server(db, redis, key_prefix, tools=[*TOOLS, WHO_AM_I]) as harness:
        await seed_tenants(db_conn, harness.market)
        async with harness.client(harness.token(scopes=["account:read"])) as client:
            assert [t.name for t in (await client.list_tools()).tools] == ["who_am_i"]
            assert structured(await client.call_tool("who_am_i", {})) == {"tenant": TENANT_A}
        async with harness.client(harness.token(scopes=["quotes:read"])) as client:
            refused = await client.call_tool("who_am_i", {})
            assert structured(refused)["reason"] == "not_entitled"


async def test_tokens_from_an_identity_provider_with_its_own_claims(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> None:
    keys = generate_keypair()
    org = str(uuid.uuid4())
    verifier = TokenVerifier(
        keys.public_pem,
        issuer=ISSUER,
        audience=AUDIENCE,
        max_lifetime_s=3600,
        tenant_claim="org_id",
        tenant_pattern=re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
    )
    async with running_server(db, redis, key_prefix, verifier=verifier, keys=keys) as harness:
        await db_conn.execute("INSERT INTO tenant_accounts (tenant_id, cash_usd) VALUES ($1, 50000)", org)
        # No jti, a provider-style sub, scopes as an ``scp`` list.
        token = sign(keys, {"sub": "auth0|65a1b2c3", "org_id": org, "scp": ["positions:read"]})
        async with harness.client(token) as client:
            book = structured(await client.call_tool("list_positions", {}))
        assert book["tenant"] == org
        assert book["cash_usd"] == "50000.00", "money is plain decimal text, never 5E+4"
        rows = await db_conn.fetch("SELECT token_id FROM tool_audit WHERE tenant_id = $1", org)
        assert [len(r["token_id"]) for r in rows] == [32], "a token without jti is audited by its digest"
        wrong = sign(keys, {"sub": "auth0|65a1b2c3", "org_id": "ACCT-DEMO-0001", "scp": ["positions:read"]})
        async with httpx2.AsyncClient(timeout=10) as http:
            response = await http.post(harness.url, json={}, headers={"Authorization": f"Bearer {wrong}"})
        assert response.status_code == 401, "the tenant must match the configured pattern"


async def test_token_id_is_the_jti_unless_missing_or_oversized() -> None:
    keys = generate_keypair()
    verifier = TokenVerifier(keys.public_pem, issuer=ISSUER, audience=AUDIENCE, max_lifetime_s=3600)
    short = await verifier.verify(sign(keys, {"sub": TENANT_A, "jti": "abc-123"}))
    huge = await verifier.verify(sign(keys, {"sub": TENANT_A, "jti": "x" * 4096}))
    assert short.token_id == "abc-123"
    assert len(huge.token_id) == 32, "an oversized jti is replaced by the token digest"


def test_symmetric_and_none_algorithms_are_refused_at_construction() -> None:
    for algorithms in (["HS256"], ["none"], [], ["RS256", "HS512"]):
        with pytest.raises(ValueError, match="asymmetric"):
            TokenVerifier(b"", issuer="i", audience="a", max_lifetime_s=60, algorithms=algorithms)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@asynccontextmanager
async def jwks_server(keys: KeyPair, kid: str) -> AsyncIterator[str]:
    public = serialization.load_pem_public_key(keys.public_pem)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(public))  # type: ignore[arg-type]
    fetches: list[int] = []

    async def jwks(request: Request) -> JSONResponse:
        fetches.append(1)
        return JSONResponse({"keys": [{**jwk, "kid": kid, "use": "sig", "alg": "RS256"}]})

    async with serving(Starlette(routes=[Route("/jwks", jwks)])) as base:
        yield base + "/jwks"


@asynccontextmanager
async def serving(app: Any) -> AsyncIterator[str]:
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    async with asyncio.timeout(10):
        while not server.started:  # noqa: ASYNC110 - uvicorn exposes a flag, not an event
            await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=10)


async def test_keys_from_a_jwks_endpoint_are_picked_by_kid_and_fail_closed() -> None:
    keys = generate_keypair()
    async with jwks_server(keys, kid="key-1") as url:
        verifier = TokenVerifier(
            JwksKeys(url, timeout_s=2), issuer=ISSUER, audience=AUDIENCE, max_lifetime_s=3600
        )
        claims = await verifier.verify(sign(keys, {"sub": TENANT_A, "scope": "quotes:read"}, kid="key-1"))
        assert claims.tenant == TENANT_A
        assert claims.scopes == frozenset({"quotes:read"})
        with pytest.raises(Exception, match="no signing key"):
            await verifier.verify(sign(keys, {"sub": TENANT_A}, kid="rotated-away"))
        imposter = generate_keypair()
        with pytest.raises(Exception, match="invalid token"):
            await verifier.verify(sign(imposter, {"sub": TENANT_A}, kid="key-1"))
    now = [0.0]
    down = TokenVerifier(
        JwksKeys(url, timeout_s=1, retry_after_s=5, monotonic=lambda: now[0]),
        issuer=ISSUER,
        audience=AUDIENCE,
        max_lifetime_s=3600,
    )
    token = sign(keys, {"sub": TENANT_A}, kid="key-1")
    with pytest.raises(Exception, match="no signing key: PyJWKClientConnectionError"):
        await down.verify(token)
    with pytest.raises(Exception, match="no signing key: key set unavailable"):
        await down.verify(token)  # within the back-off: refused without another fetch
    now[0] = 6.0
    with pytest.raises(Exception, match="no signing key: PyJWKClientConnectionError"):
        await down.verify(token)  # back-off over: fetched again, still down


async def test_a_fetch_timeout_under_a_second_is_kept_not_truncated_to_zero() -> None:
    keys = generate_keypair()
    async with jwks_server(keys, kid="key-1") as url:
        verifier = TokenVerifier(
            JwksKeys(url, timeout_s=0.5), issuer=ISSUER, audience=AUDIENCE, max_lifetime_s=3600
        )
        claims = await verifier.verify(sign(keys, {"sub": TENANT_A}, kid="key-1"))
    assert claims.tenant == TENANT_A


async def test_oauth_protected_resource_metadata_is_published_and_named_on_401(
    db: SingleConnectionSource, redis: aioredis.Redis, key_prefix: str
) -> None:
    resource = ProtectedResource(
        resource="https://mcp.example.com/mcp",
        authorization_servers=["https://auth.example.com"],
        scopes_supported=["quotes:read"],
    )
    async with running_server(db, redis, key_prefix, resource=resource) as harness:
        base = harness.url.removesuffix("/mcp")
        async with httpx2.AsyncClient(timeout=10) as http:
            document = await http.get(base + "/.well-known/oauth-protected-resource/mcp")
            anonymous = await http.post(harness.url, json={})
            forged = await http.post(harness.url, json={}, headers={"Authorization": "Bearer not-a-jwt"})
    assert document.status_code == 200
    assert document.json() == {
        "resource": "https://mcp.example.com/mcp",
        "authorization_servers": ["https://auth.example.com"],
        "scopes_supported": ["quotes:read"],
        "bearer_methods_supported": ["header"],
    }
    assert anonymous.status_code == forged.status_code == 401
    metadata = 'resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'
    assert metadata in anonymous.headers["www-authenticate"]
    assert "error=" not in anonymous.headers["www-authenticate"], "no token: a bare challenge"
    assert 'error="invalid_token"' in forged.headers["www-authenticate"]


@pytest.mark.parametrize(
    ("resource", "servers"),
    [
        ("mcp.example.com/mcp", ["https://a"]),
        ("https://mcp.example.com/mcp?x=1", ["https://a"]),
        ("https://m/", []),
    ],
)
def test_protected_resource_metadata_is_validated(resource: str, servers: list[str]) -> None:
    with pytest.raises(ValueError, match=r"resource|authorization server"):
        ProtectedResource(resource=resource, authorization_servers=servers)


async def test_websockets_never_reach_the_mcp_app() -> None:
    reached: list[str] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        reached.append(scope["type"])

    verifier = TokenVerifier(b"", issuer="i", audience="a", max_lifetime_s=60)
    guard = GuardMiddleware(inner, verifier=verifier, max_body_bytes=1024)
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await guard({"type": "websocket", "path": "/mcp", "headers": []}, receive, send)
    assert reached == []
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_create_mcp_app_serves_from_settings_alone(
    tmp_path: Path, scratch_database: str, key_prefix: str
) -> None:
    keys = generate_keypair()
    path = tmp_path / "issuer.pub.pem"
    path.write_bytes(keys.public_pem)
    settings = Settings(
        database_url=scratch_database,
        redis_url=REDIS_URL,
        redis_key_prefix=key_prefix,
        mcp_public_key_file=str(path),
        mcp_issuer=ISSUER,
        mcp_audience=AUDIENCE,
        mcp_max_body_bytes=BODY_CAP,
    )
    service = await create_mcp_app(settings, market=SyntheticMarket())
    try:
        async with serving(service.app) as base:
            async with httpx2.AsyncClient(timeout=10) as anonymous:
                refused = await anonymous.post(base + "/mcp", json={})
            token = sign(keys, {"sub": TENANT_A, "scope": "quotes:read"})
            async with (
                httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10) as http,
                Client(streamable_http_client(base + "/mcp", http_client=http), mode="legacy") as client,
            ):
                quote = structured(await client.call_tool("get_quote", {"symbol": "ALFA"}))
        assert refused.status_code == 401
        assert quote["symbol"] == "ALFA"
    finally:
        await service.aclose()
    with pytest.raises(ValueError, match="exactly one"):
        await create_mcp_app(
            Settings(**{**settings.model_dump(), "mcp_jwks_url": "http://localhost:1/jwks"}),
            market=SyntheticMarket(),
        )


async def test_create_mcp_app_reads_tenants_as_the_configured_app_role(
    tmp_path: Path, scratch_database: str, key_prefix: str
) -> None:
    keys = generate_keypair()
    path = tmp_path / "issuer.pub.pem"
    path.write_bytes(keys.public_pem)
    settings = Settings(
        database_url=scratch_database,
        redis_url=REDIS_URL,
        redis_key_prefix=key_prefix,
        mcp_public_key_file=str(path),
        mcp_issuer=ISSUER,
        mcp_audience=AUDIENCE,
        db_app_role="failclosed_no_such_app_role",  # another deployment's name, never made here
    )
    service = await create_mcp_app(settings, market=SyntheticMarket())
    try:
        async with serving(service.app) as base:
            token = sign(keys, {"sub": TENANT_A, "scope": "positions:read"})
            async with (
                httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10) as http,
                Client(streamable_http_client(base + "/mcp", http_client=http), mode="legacy") as client,
            ):
                result = await client.call_tool("list_positions", {})
    finally:
        await service.aclose()
    assert result.is_error
    assert structured(result)["reason"] == "storage_unavailable", "the role it was told to use does not exist"


@pytest.mark.parametrize("role", ["", "Failclosed_App", 'app"; DROP TABLE tenant_accounts; --'])
def test_the_repository_refuses_an_app_role_that_is_not_a_plain_identifier(role: str) -> None:
    with pytest.raises(ValueError, match="not a lowercase SQL identifier"):
        TenantRepository(cast(ConnectionSource, None), timeout_s=5, app_role=role)


async def test_create_mcp_app_refuses_settings_that_do_not_name_both_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_connection(*args: object, **kwargs: object) -> None:
        raise AssertionError("connected to a store nobody named")

    monkeypatch.setattr("failclosed.mcp.app.create_pool", no_connection)
    with pytest.raises(MissingSettingError, match="FAILCLOSED_DATABASE_URL, FAILCLOSED_REDIS_URL"):
        await create_mcp_app(Settings(mcp_jwks_url="http://localhost:1/jwks"), market=SyntheticMarket())


async def test_create_mcp_app_with_a_malformed_redis_url_leaves_no_pool_open(
    tmp_path: Path, scratch_database: str
) -> None:
    path = tmp_path / "issuer.pub.pem"
    path.write_bytes(generate_keypair().public_pem)
    settings = Settings(
        database_url=scratch_database,
        redis_url="localhost:6379/1",  # no scheme
        mcp_public_key_file=str(path),
        mcp_issuer=ISSUER,
        mcp_audience=AUDIENCE,
    )
    for _ in range(3):  # a service that retries its start-up
        with pytest.raises(ValueError, match="scheme"):
            await create_mcp_app(settings, market=SyntheticMarket())
    assert await backends(scratch_database) == 0, "no Postgres connection outlives a failed start"


def test_cash_and_marks_are_plain_decimal_text() -> None:
    from failclosed.mcp.tools import money_text

    assert money_text(Decimal("5E+4")) == "50000"
    assert money_text(Decimal("5E+4").quantize(Decimal("0.01"))) == "50000.00"
