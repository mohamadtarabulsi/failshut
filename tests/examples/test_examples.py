"""The examples in ``examples/`` run as documented, against a fresh database."""

from __future__ import annotations

import importlib.util
import json
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from agentfuse.core.settings import Settings
from agentfuse.mcp.keys import generate_keypair
from tests.conftest import REDIS_URL, ROOT
from tests.mcp.test_adoption import serving, sign, structured

EXAMPLES = ROOT / "examples"


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"example_{name}", EXAMPLES / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def settings_for(database_url: str, key_prefix: str, **extra: Any) -> Settings:
    return Settings(database_url=database_url, redis_url=REDIS_URL, redis_key_prefix=key_prefix, **extra)


async def test_gateway_quickstart_falls_back_scrubs_and_bills(
    scratch_database: str, key_prefix: str, capsys: pytest.CaptureFixture[str]
) -> None:
    response = await load("gateway_quickstart").run(settings_for(scratch_database, key_prefix))
    assert response.provider == "backup-backend"
    assert response.pii_redactions >= 1
    assert "7946" not in response.text, "the phone number never reached the provider"
    assert response.cost_usd > Decimal(0)
    assert "served by backup-model" in capsys.readouterr().out


async def test_mcp_server_example_serves_its_own_tool_to_a_scoped_token(
    scratch_database: str, key_prefix: str, tmp_path: Path
) -> None:
    keys = generate_keypair()
    key_file = tmp_path / "issuer.pub.pem"
    key_file.write_bytes(keys.public_pem)
    settings = settings_for(
        scratch_database,
        key_prefix,
        mcp_public_key_file=str(key_file),
        mcp_issuer="agentfuse-test-issuer",
        mcp_audience="agentfuse-test",
    )
    service = await load("mcp_server").build(settings)
    try:
        async with serving(service.app) as base:
            claims = {"iss": "agentfuse-test-issuer", "aud": "agentfuse-test", "sub": "ACCT-DEMO-0001"}
            token = sign(keys, {**claims, "scope": "spreads:read"})
            async with (
                httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10) as http,
                Client(streamable_http_client(base + "/mcp", http_client=http), mode="legacy") as client,
            ):
                listed = [tool.name for tool in (await client.list_tools()).tools]
                spread = structured(await client.call_tool("quoted_spread", {"symbol": "ALFA"}))
                extra = structured(await client.call_tool("quoted_spread", {"symbol": "ALFA", "tenant": "X"}))
    finally:
        await service.aclose()
    assert listed == ["quoted_spread"], "a token sees only the tools its scopes allow"
    assert spread == {"tenant": "ACCT-DEMO-0001", "symbol": "ALFA", "spread": "0.02"}
    assert extra["refused"] is True


async def test_point_in_time_example_hides_the_restatement_until_it_was_known(
    scratch_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    example = load("point_in_time")
    before, after = await example.run(Settings(database_url=scratch_database))
    assert (before, after) == (Decimal("120.0"), Decimal("95.0"))
    assert "training row rejected" in capsys.readouterr().out
    assert await example.run(Settings(database_url=scratch_database)) == (before, after), "it can be rerun"


async def test_openrouter_quickstart_prices_falls_back_and_scrubs(
    scratch_database: str,
    key_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test-key-0000")
    listing = {
        "data": [
            {
                "id": model,
                "architecture": {"output_modalities": ["text"]},
                "supported_parameters": ["max_tokens"],
                "pricing": {"prompt": "0.0000002", "completion": "0.0000006"},
            }
            for model in ("acme/primary", "acme/backup")
        ]
    }
    sent: list[dict[str, Any]] = []

    def openrouter(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/v1/models":
            return httpx2.Response(200, json=listing)
        if request.url.path.endswith("/endpoints"):
            return httpx2.Response(200, json={"data": {"endpoints": [listing["data"][0]]}})
        body = json.loads(request.content)
        sent.append(body)
        if body["model"] == "acme/primary":
            return httpx2.Response(502, json={"error": {"code": 502, "message": "upstream down"}})
        message = {"role": "assistant", "content": "So a crash mid-call cannot overspend."}
        return httpx2.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": message}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 9},
            },
        )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(openrouter)) as client:
        response = await load("openrouter_quickstart").run(
            settings_for(scratch_database, key_prefix), ["acme/primary", "acme/backup"], client=client
        )
    assert response is not None
    assert (response.provider, response.model) == ("openrouter", "acme/backup")
    assert [body["model"] for body in sent] == ["acme/primary", "acme/backup"]
    assert response.pii_redactions >= 1
    assert all("jane@example.com" not in json.dumps(body) for body in sent), "the email never left"
    assert response.cost_usd == (Decimal(40) * Decimal("0.2") + Decimal(9) * Decimal("0.6")) / 1_000_000
    out = capsys.readouterr().out
    assert "acme/primary: $0.200000 in, $0.600000 out per million tokens" in out
    assert "served by acme/backup via openrouter" in out


def test_openrouter_quickstart_explains_what_it_needs(monkeypatch: pytest.MonkeyPatch) -> None:
    example = load("openrouter_quickstart")
    monkeypatch.setattr("sys.argv", ["openrouter_quickstart.py"])
    with pytest.raises(SystemExit, match="usage"):
        example.main()
    entry = {
        "id": "acme/primary",
        "architecture": {"output_modalities": ["text"]},
        "supported_parameters": ["max_tokens"],
        "pricing": {"prompt": "0.0000002", "completion": "0.0000006"},
    }

    def openrouter(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/endpoints"):
            return httpx2.Response(200, json={"data": {"endpoints": [entry]}})
        return httpx2.Response(200, json={"data": [entry]})

    real = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2, "AsyncClient", lambda **kw: real(transport=httpx2.MockTransport(openrouter), **kw)
    )
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr("sys.argv", ["openrouter_quickstart.py", "acme/primary"])
    with pytest.raises(SystemExit, match=r"set OPENROUTER_API_KEY .* to call them"):
        example.main()
    monkeypatch.setattr("sys.argv", ["openrouter_quickstart.py", "acme/unknown"])
    with pytest.raises(SystemExit, match="acme/unknown: not in OpenRouter's model list"):
        example.main()
