"""The examples in ``examples/`` run as documented, against a fresh database."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from failshut.core.settings import Settings
from failshut.mcp import Quote, ToolRefusalError, UnknownSymbolError, create_mcp_app
from failshut.mcp.keys import generate_keypair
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
        mcp_issuer="failshut-test-issuer",
        mcp_audience="failshut-test",
    )
    service = await load("mcp_server").build(settings)
    try:
        async with serving(service.app) as base:
            claims = {"iss": "failshut-test-issuer", "aud": "failshut-test", "sub": "ACCT-DEMO-0001"}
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


T0 = datetime(2026, 1, 5, 15, 0, tzinfo=UTC)


def quote_at(symbol: str, asof: datetime, bid: str = "99.99", ask: str = "100.01") -> Quote:
    return Quote(symbol=symbol, bid=Decimal(bid), ask=Decimal(ask), last=Decimal("100"), asof=asof)


class Feed:
    def __init__(self) -> None:
        self.quotes: dict[str, Quote] = {}
        self.fail: Exception | None = None
        self.asked: list[frozenset[str]] = []

    async def __call__(self, symbols: frozenset[str]) -> dict[str, Quote]:
        self.asked.append(symbols)
        if self.fail is not None:
            raise self.fail
        return dict(self.quotes)


def cached_market(feed: Feed, now: list[datetime]) -> Any:
    return load("live_market").CachedMarket({"ALFA", "BRVO"}, feed, max_age_s=5, clock=lambda: now[0])


async def test_live_market_serves_a_fresh_quote_and_refuses_it_once_stale() -> None:
    feed, now = Feed(), [T0]
    market = cached_market(feed, now)
    feed.quotes = {"ALFA": quote_at("ALFA", T0)}
    await market.refresh()
    assert feed.asked == [frozenset({"ALFA", "BRVO"})]
    assert market.quote("ALFA").bid == Decimal("99.99")
    now[0] = T0 + timedelta(seconds=5)
    assert market.quote("ALFA").asof == T0, "exactly max_age_s old is still served"
    now[0] = T0 + timedelta(seconds=5, microseconds=1)
    with pytest.raises(ToolRefusalError) as refused:
        market.quote("ALFA")
    assert refused.value.reason == "stale_quote"


async def test_live_market_refuses_unknown_and_never_fetched_symbols() -> None:
    market = cached_market(Feed(), [T0])
    assert market.is_known("ALFA")
    assert not market.is_known("ZZZZ")
    with pytest.raises(UnknownSymbolError):
        market.quote("ZZZZ")
    with pytest.raises(ToolRefusalError, match="no current quote for BRVO"):
        market.quote("BRVO")


@pytest.mark.parametrize("error", [ConnectionError("down"), TimeoutError()])
async def test_live_market_keeps_the_old_quote_when_a_fetch_fails(error: Exception) -> None:
    feed, now = Feed(), [T0]
    market = cached_market(feed, now)
    feed.quotes = {"ALFA": quote_at("ALFA", T0)}
    await market.refresh()
    feed.fail = error
    now[0] = T0 + timedelta(seconds=3)
    await market.refresh()
    assert market.quote("ALFA").asof == T0
    now[0] = T0 + timedelta(seconds=6)
    with pytest.raises(ToolRefusalError):
        market.quote("ALFA")


async def test_live_market_ignores_a_fetch_that_returns_no_mapping() -> None:
    async def broken(symbols: frozenset[str]) -> Any:
        return None

    market = load("live_market").CachedMarket({"ALFA"}, broken)
    await market.refresh()
    with pytest.raises(ToolRefusalError):
        market.quote("ALFA")


async def test_live_market_gives_up_on_a_fetch_that_hangs() -> None:
    async def hang(symbols: frozenset[str]) -> dict[str, Quote]:
        await asyncio.Event().wait()
        return {}

    market = load("live_market").CachedMarket({"ALFA"}, hang, fetch_timeout_s=0.01)
    await market.refresh()
    with pytest.raises(ToolRefusalError):
        market.quote("ALFA")


@pytest.mark.parametrize(
    ("symbol", "quote"),
    [
        ("ZZZZ", quote_at("ZZZZ", T0)),  # outside the universe
        ("ALFA", quote_at("BRVO", T0)),  # labelled as another symbol
        ("ALFA", quote_at("ALFA", T0, bid="100.02", ask="100.01")),  # crossed
        ("ALFA", quote_at("ALFA", T0, bid="0", ask="100.01")),  # no bid
        ("ALFA", quote_at("ALFA", T0 + timedelta(seconds=1))),  # from the future
        ("ALFA", quote_at("ALFA", T0, bid="NaN")),  # not a number
        ("ALFA", quote_at("ALFA", T0.replace(tzinfo=None))),  # no timezone
        ("ALFA", "100.00"),  # not a Quote
    ],
)
async def test_live_market_drops_a_quote_that_fails_the_checks(symbol: str, quote: Any) -> None:
    feed = Feed()
    market = cached_market(feed, [T0])
    feed.quotes = {symbol: quote}
    await market.refresh()
    with pytest.raises((ToolRefusalError, UnknownSymbolError)):
        market.quote(symbol)


async def test_live_market_keeps_the_newer_quote_and_accepts_a_locked_market() -> None:
    feed, now = Feed(), [T0]
    market = cached_market(feed, now)
    feed.quotes = {"ALFA": quote_at("ALFA", T0, bid="100.01", ask="100.01")}
    await market.refresh()
    feed.quotes = {"ALFA": quote_at("ALFA", T0 - timedelta(seconds=1), bid="1", ask="2")}
    await market.refresh()
    assert market.quote("ALFA").bid == Decimal("100.01"), "an older quote does not replace a newer one"


async def test_live_market_refuses_a_stale_quote_through_the_mcp_server(
    scratch_database: str, key_prefix: str, tmp_path: Path
) -> None:
    keys = generate_keypair()
    key_file = tmp_path / "issuer.pub.pem"
    key_file.write_bytes(keys.public_pem)
    settings = settings_for(
        scratch_database,
        key_prefix,
        mcp_public_key_file=str(key_file),
        mcp_issuer="failshut-test-issuer",
        mcp_audience="failshut-test",
    )
    feed, now = Feed(), [T0]
    market = cached_market(feed, now)
    feed.quotes = {"ALFA": quote_at("ALFA", T0)}
    await market.refresh()
    service = await create_mcp_app(settings, market=market)
    try:
        async with serving(service.app) as base:
            claims = {"iss": "failshut-test-issuer", "aud": "failshut-test", "sub": "ACCT-DEMO-0001"}
            token = sign(keys, {**claims, "scope": "quotes:read"})
            async with (
                httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=10) as http,
                Client(streamable_http_client(base + "/mcp", http_client=http), mode="legacy") as client,
            ):
                fresh = structured(await client.call_tool("get_quote", {"symbol": "ALFA"}))
                now[0] = T0 + timedelta(seconds=10)
                stale = structured(await client.call_tool("get_quote", {"symbol": "ALFA"}))
    finally:
        await service.aclose()
    assert fresh["bid"] == "99.99"
    assert stale == {"refused": True, "reason": "stale_quote", "detail": "no current quote for ALFA"}
