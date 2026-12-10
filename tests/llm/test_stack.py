"""The library's gateway factory: validation, and a service wired from settings alone."""

from __future__ import annotations

from decimal import Decimal

import asyncpg
import pytest
import redis.asyncio as aioredis

from failclosed.core.db import SingleConnectionSource
from failclosed.core.settings import MissingSettingError, Settings
from failclosed.llm.errors import ProviderUnavailableError, SpendCapEngagedError
from failclosed.llm.pricing import ModelPrice
from failclosed.llm.router import ModelSpec
from failclosed.llm.stack import GatewayLimits, build_gateway, create_gateway
from failclosed.llm.types import LLMRequest, Message, ProviderRequest, ProviderResponse, Usage
from tests.conftest import REDIS_URL, backends

PRICE = ModelPrice(
    input_per_mtok=Decimal("1"),
    output_per_mtok=Decimal("2"),
    cache_read_per_mtok=Decimal("0.1"),
    cache_write_per_mtok=Decimal("1.25"),
)


class EchoProvider:
    """The smallest useful provider: a name and an async ``complete``."""

    def __init__(self, name: str, *, down: bool = False) -> None:
        self._name = name
        self.down = down
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    async def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.calls += 1
        if self.down:
            raise ProviderUnavailableError("503")
        return ProviderResponse(
            model=request.model,
            text="echo: " + request.messages[-1].content,
            usage=Usage(input_tokens=10, output_tokens=5),
        )


def request(text: str = "hello") -> LLMRequest:
    return LLMRequest(tier="standard", messages=(Message(role="user", content=text),), max_output_tokens=50)


MODELS = [
    ModelSpec(name="primary", provider="p1", price=PRICE),
    ModelSpec(name="backup", provider="p2", price=PRICE),
]
TIERS = {"standard": ["primary", "backup"]}


async def test_build_gateway_refuses_inconsistent_wiring(
    db: SingleConnectionSource, redis: aioredis.Redis
) -> None:
    providers = [EchoProvider("p1"), EchoProvider("p2")]
    with pytest.raises(ValueError, match="two providers"):
        build_gateway(db, redis, providers=[*providers, EchoProvider("p1")], models=MODELS, tiers=TIERS)
    with pytest.raises(ValueError, match="not given"):
        build_gateway(db, redis, providers=providers[:1], models=MODELS, tiers=TIERS)
    with pytest.raises(ValueError, match="at least one provider"):
        build_gateway(db, redis, providers=[], models=[], tiers={})
    with pytest.raises(ValueError, match="unknown models"):
        build_gateway(db, redis, providers=providers, models=MODELS, tiers={"standard": ["missing"]})
    limits = GatewayLimits(tier_budgets_usd={"premium": Decimal(10)})
    with pytest.raises(ValueError, match="tiers that do not exist"):
        build_gateway(db, redis, providers=providers, models=MODELS, tiers=TIERS, limits=limits)


async def test_build_gateway_serves_and_falls_back_with_your_provider(
    db: SingleConnectionSource, db_conn: asyncpg.Connection, redis: aioredis.Redis, key_prefix: str
) -> None:
    p1, p2 = EchoProvider("p1", down=True), EchoProvider("p2")
    stack = build_gateway(db, redis, providers=[p1, p2], models=MODELS, tiers=TIERS, key_prefix=key_prefix)
    response = await stack.gateway.complete(request())
    assert response.text == "echo: hello"
    assert [model for model, _ in response.attempts] == ["primary", "backup"]
    rows = await db_conn.fetch(
        "SELECT provider, model, state, cost_usd FROM llm_cost_ledger ORDER BY provider"
    )
    assert [(r["provider"], r["model"], r["state"]) for r in rows] == [
        ("p1", "primary", "released"),
        ("p2", "backup", "billed"),
    ], "the failed primary was reserved before the call, then released at zero"
    assert [r["cost_usd"] for r in rows] == [Decimal(0), response.cost_usd]
    assert await stack.gateway.drain(timeout_s=1)


async def test_create_gateway_refuses_settings_that_do_not_name_both_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_connection(*args: object, **kwargs: object) -> None:
        raise AssertionError("connected to a store nobody named")

    monkeypatch.setattr("failclosed.llm.stack.create_pool", no_connection)
    for settings, missing in [
        (Settings(), "FAILCLOSED_DATABASE_URL, FAILCLOSED_REDIS_URL"),
        (Settings(database_url="postgresql://app@localhost:5432/app"), "FAILCLOSED_REDIS_URL"),
    ]:
        with pytest.raises(MissingSettingError, match=missing):
            await create_gateway(
                settings, providers=[EchoProvider("p1"), EchoProvider("p2")], models=MODELS, tiers=TIERS
            )


async def test_create_gateway_wires_limits_telemetry_and_budgets_from_settings(
    scratch_database: str, key_prefix: str
) -> None:
    settings = Settings(
        database_url=scratch_database,
        redis_url=REDIS_URL,
        redis_key_prefix=key_prefix,
        breaker_failure_threshold=1,
        tier_monthly_budget_usd=Decimal("0.00001"),
        # Each call costs $0.00002 and reserves a worst case of about $0.000127 first:
        # two calls fit under the cap, the third's worst case does not.
        global_monthly_cap_usd=Decimal("0.00015"),
    )
    p1, p2 = EchoProvider("p1", down=True), EchoProvider("p2")
    service = await create_gateway(settings, providers=[p1, p2], models=MODELS, tiers=TIERS)
    try:
        first = await service.gateway.complete(request())
        assert first.provider == "p2", "the primary is down: the call falls back"
        second = await service.gateway.complete(request())
        assert second.attempts[0] == ("primary", "breaker_open"), "one failure opened the breaker"
        assert p1.calls == 1
        with pytest.raises(SpendCapEngagedError, match="monthly cap reached"):
            await service.gateway.complete(request())
        with pytest.raises(SpendCapEngagedError):
            await service.gateway.complete(request("a call that would fit still waits for an operator"))
    finally:
        await service.aclose()
    conn = await asyncpg.connect(scratch_database)
    try:
        transitions = await conn.fetch("SELECT breaker_key, to_state FROM breaker_transitions")
        alerts = await conn.fetchval("SELECT count(*) FROM llm_budget_alerts WHERE tier = 'standard'")
        flag = await conn.fetchval("SELECT engaged FROM spend_cap_flags WHERE scope = 'global'")
    finally:
        await conn.close()
    assert [(r["breaker_key"], r["to_state"]) for r in transitions] == [("primary", "open")]
    assert alerts == 4, "a tiny tier budget crosses every alert threshold once"
    assert flag is True
    redis = aioredis.from_url(REDIS_URL)
    try:
        assert [key async for key in redis.scan_iter(match=f"{key_prefix}:*")], "keys use the prefix"
        await redis.delete(*[key async for key in redis.scan_iter(match=f"{key_prefix}:*")])
    finally:
        await redis.aclose()


async def test_create_gateway_with_a_malformed_redis_url_leaves_no_pool_open(scratch_database: str) -> None:
    settings = Settings(database_url=scratch_database, redis_url="localhost:6379/1")  # no scheme
    for _ in range(3):  # a service that retries its start-up
        with pytest.raises(ValueError, match="scheme"):
            await create_gateway(
                settings, providers=[EchoProvider("p1"), EchoProvider("p2")], models=MODELS, tiers=TIERS
            )
    assert await backends(scratch_database) == 0, "no Postgres connection outlives a failed start"
