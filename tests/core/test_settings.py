"""Settings come from AGENTFUSE_* variables and are validated."""

import re
from decimal import Decimal

import pytest
from pydantic import ValidationError

from agentfuse.core.db import DirectSource, create_pool
from agentfuse.core.decimal_money import MoneyError
from agentfuse.core.settings import (
    MAX_TIMEOUT_S,
    MAX_WINDOW_S,
    MissingSettingError,
    Settings,
    UnknownSettingError,
)
from tests.conftest import ROOT

FLOAT_FIELDS = sorted(name for name, field in Settings.model_fields.items() if field.annotation is float)
MONEY_FIELDS = sorted(name for name, field in Settings.model_fields.items() if field.annotation is Decimal)


def test_defaults_are_illustrative_and_overridable() -> None:
    settings = Settings.from_env(
        {
            "AGENTFUSE_GLOBAL_MONTHLY_CAP_USD": "12.50",
            "AGENTFUSE_MCP_PORT": "9000",
            "AGENTFUSE_BREAKER_WINDOW_S": "15",
            "UNRELATED": "ignored",
        }
    )
    assert settings.global_monthly_cap_usd == Decimal("12.50")
    assert settings.mcp_port == 9000
    assert settings.breaker_window_s == 15.0
    assert Settings.from_env({}).max_loss_limit_usd == Decimal("25000")
    assert Settings.from_env({}).redis_key_prefix == "agentfuse"
    assert Settings.from_env({"AGENTFUSE_REDIS_KEY_PREFIX": "acme:prod"}).redis_key_prefix == "acme:prod"
    assert Settings.from_env({}).db_app_role == "agentfuse_app"
    assert Settings.from_env({"AGENTFUSE_DB_APP_ROLE": "acme_staging_app"}).db_app_role == "acme_staging_app"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("AGENTFUSE_MCP_PORT", "0"),
        ("AGENTFUSE_DB_STATEMENT_TIMEOUT_S", "-1"),
        ("AGENTFUSE_KILL_SWITCH_CONFIRMATION", "short"),
        ("AGENTFUSE_SPEND_CAP_CONFIRMATION", "short"),
        ("AGENTFUSE_SPEND_CAP_CONFIRMATION", " " * 8),
        ("AGENTFUSE_KILL_SWITCH_CONFIRMATION", " " * 8),
        ("AGENTFUSE_KILL_SWITCH_CONFIRMATION", "\t\n" * 4),
        ("AGENTFUSE_REDIS_KEY_PREFIX", ""),
        ("AGENTFUSE_REDIS_KEY_PREFIX", "two words"),
        ("AGENTFUSE_DB_APP_ROLE", ""),
        ("AGENTFUSE_DB_APP_ROLE", "Acme_App"),
        ("AGENTFUSE_DB_APP_ROLE", 'app"; DROP ROLE x; --'),
        ("AGENTFUSE_DB_APP_ROLE", "a" * 64),
    ],
)
def test_bad_values_are_refused(name: str, value: str) -> None:
    with pytest.raises(ValidationError):
        Settings.from_env({name: value})


@pytest.mark.parametrize("value", ["-5", "NaN", "lots"])
def test_money_limits_must_be_finite_and_non_negative(value: str) -> None:
    with pytest.raises(MoneyError):
        Settings.from_env({"AGENTFUSE_DAILY_CAP_USD_PER_PROVIDER": value})


@pytest.mark.parametrize("value", ["inf", "-inf", "Infinity", "nan", "NaN"])
def test_float_settings_refuse_infinity_and_nan(value: str) -> None:
    with pytest.raises(ValidationError, match="finite"):
        Settings.from_env({"AGENTFUSE_PROVIDER_TIMEOUT_S": value})


@pytest.mark.parametrize("name", FLOAT_FIELDS)
def test_every_float_setting_refuses_infinity_when_constructed_directly(name: str) -> None:
    with pytest.raises(ValidationError, match="finite"):
        Settings(**{name: float("inf")})  # type: ignore[arg-type]


def test_a_huge_but_finite_timeout_is_refused() -> None:
    with pytest.raises(ValidationError, match="less than or equal"):
        Settings.from_env({"AGENTFUSE_PROVIDER_TIMEOUT_S": "1e308"})


@pytest.mark.parametrize("name", FLOAT_FIELDS)
def test_every_float_setting_has_an_upper_bound(name: str) -> None:
    bound = MAX_WINDOW_S if name.startswith("breaker_") else MAX_TIMEOUT_S
    assert getattr(Settings(**{name: bound}), name) == bound  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="less than or equal"):
        Settings(**{name: bound * 2})  # type: ignore[arg-type]


@pytest.mark.parametrize("name", MONEY_FIELDS)
@pytest.mark.parametrize("amount", ["-0.01", "-5", "NaN", "Infinity"])
def test_money_settings_refuse_negative_or_non_finite_amounts_when_constructed_directly(
    name: str, amount: str
) -> None:
    with pytest.raises(ValidationError):
        Settings(**{name: Decimal(amount)})  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["kill_switch_confirmation", "spend_cap_confirmation"])
def test_a_blank_confirmation_phrase_is_refused_when_constructed_directly(name: str) -> None:
    with pytest.raises(ValidationError, match="pattern"):
        Settings(**{name: " " * 12})  # type: ignore[arg-type]


def test_changing_a_setting_through_a_new_instance_is_validated() -> None:
    settings = Settings()
    changed = Settings(**{**settings.model_dump(), "provider_timeout_s": 12.5})
    assert changed.provider_timeout_s == 12.5
    with pytest.raises(ValidationError):
        Settings(**{**settings.model_dump(), "provider_timeout_s": -5})


def test_a_bad_money_variable_is_named_in_the_error() -> None:
    with pytest.raises(MoneyError, match="AGENTFUSE_GLOBAL_MONTHLY_CAP_USD"):
        Settings.from_env({"AGENTFUSE_GLOBAL_MONTHLY_CAP_USD": "-5"})


def test_a_zero_money_limit_is_allowed() -> None:
    assert Settings(daily_cap_usd_per_provider=Decimal(0)).daily_cap_usd_per_provider == Decimal(0)


def test_the_stores_have_no_default_so_a_forgotten_url_is_refused() -> None:
    settings = Settings.from_env({"AGENTFUSE_REDIS_URL": "redis://localhost:6379/4"})
    with pytest.raises(MissingSettingError) as caught:
        settings.require("database_url", "redis_url")
    assert caught.value.names == ["AGENTFUSE_DATABASE_URL"]
    assert "AGENTFUSE_DATABASE_URL not set" in str(caught.value)
    with pytest.raises(MissingSettingError, match="AGENTFUSE_DATABASE_URL, AGENTFUSE_REDIS_URL"):
        Settings.from_env({"AGENTFUSE_DATABASE_URL": " "}).require("database_url", "redis_url")
    settings.require("redis_url")
    with pytest.raises(KeyError, match="not a setting"):
        settings.require("database_uri")


async def test_an_empty_database_url_never_falls_back_to_libpq_defaults() -> None:
    with pytest.raises(ValueError, match="AGENTFUSE_DATABASE_URL"):
        DirectSource("", connect_timeout_s=1, statement_timeout_s=1)
    with pytest.raises(ValueError, match="AGENTFUSE_DATABASE_URL"):
        await create_pool(" ", connect_timeout_s=1, statement_timeout_s=1)


def test_unknown_agentfuse_variables_are_refused_and_listed() -> None:
    env = {
        "AGENTFUSE_DAILY_CAP_USD": "1",  # the field is daily_cap_usd_per_provider
        "AGENTFUSE_MCP_PROT": "9000",
        "AGENTFUSE_GLOBAL_MONTHLY_CAP_USD": "12.50",
        "UNRELATED": "ignored",
    }
    with pytest.raises(UnknownSettingError) as caught:
        Settings.from_env(env)
    assert caught.value.names == ["AGENTFUSE_DAILY_CAP_USD", "AGENTFUSE_MCP_PROT"]
    assert "AGENTFUSE_DAILY_CAP_USD, AGENTFUSE_MCP_PROT" in str(caught.value)


def test_variables_read_outside_settings_are_accepted() -> None:
    settings = Settings.from_env(
        {
            "AGENTFUSE_TEST_DATABASE_URL": "postgresql://agentfuse:agentfuse@localhost:5432/agentfuse_test",
            "AGENTFUSE_TEST_REDIS_URL": "redis://localhost:6379/15",
            "AGENTFUSE_ANTHROPIC_ENABLED": "0",
            "AGENTFUSE_SPEND_CAP_CONFIRMATION": "I confirm the budget is reviewed",
        }
    )
    assert settings.database_url == Settings().database_url


def _documented_names() -> set[str]:
    files = [
        ROOT / name for name in (".env.example", "README.md", "Makefile", "docker-compose.yml", "Dockerfile")
    ]
    files += [*(ROOT / ".github").rglob("*.yml"), *(ROOT / "docs").rglob("*.md")]
    names: set[str] = set()
    for path in files:
        names |= set(re.findall(r"\bAGENTFUSE_[A-Z0-9_]*[A-Z0-9]\b", path.read_text(encoding="utf-8")))
    return names


def test_env_example_lists_every_setting() -> None:
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    listed = set(re.findall(r"^(AGENTFUSE_[A-Z0-9_]+)=", text, flags=re.MULTILINE))
    fields = {f"AGENTFUSE_{name.upper()}" for name in Settings.model_fields}
    assert sorted(fields - listed) == []


def test_every_variable_the_repository_documents_is_accepted() -> None:
    names = _documented_names()
    assert {"AGENTFUSE_TEST_DATABASE_URL", "AGENTFUSE_ANTHROPIC_ENABLED", "AGENTFUSE_MCP_PORT"} <= names
    defaults = Settings()
    for name in sorted(names):
        field = name.removeprefix("AGENTFUSE_").lower()
        value = str(getattr(defaults, field)) if field in Settings.model_fields else "1"
        Settings.from_env({name: value})
