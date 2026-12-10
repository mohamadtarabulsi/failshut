"""Settings come from FAILCLOSED_* variables and are validated."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from failclosed.core.decimal_money import MoneyError
from failclosed.core.settings import Settings


def test_defaults_are_illustrative_and_overridable() -> None:
    settings = Settings.from_env(
        {
            "FAILCLOSED_GLOBAL_MONTHLY_CAP_USD": "12.50",
            "FAILCLOSED_MCP_PORT": "9000",
            "FAILCLOSED_BREAKER_WINDOW_S": "15",
            "UNRELATED": "ignored",
        }
    )
    assert settings.global_monthly_cap_usd == Decimal("12.50")
    assert settings.mcp_port == 9000
    assert settings.breaker_window_s == 15.0
    assert Settings.from_env({}).max_loss_limit_usd == Decimal("25000")
    assert Settings.from_env({}).redis_key_prefix == "failclosed"
    assert Settings.from_env({"FAILCLOSED_REDIS_KEY_PREFIX": "acme:prod"}).redis_key_prefix == "acme:prod"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FAILCLOSED_MCP_PORT", "0"),
        ("FAILCLOSED_DB_STATEMENT_TIMEOUT_S", "-1"),
        ("FAILCLOSED_KILL_SWITCH_CONFIRMATION", "short"),
        ("FAILCLOSED_SPEND_CAP_CONFIRMATION", "short"),
        ("FAILCLOSED_SPEND_CAP_CONFIRMATION", " " * 8),
        ("FAILCLOSED_REDIS_KEY_PREFIX", ""),
        ("FAILCLOSED_REDIS_KEY_PREFIX", "two words"),
    ],
)
def test_bad_values_are_refused(name: str, value: str) -> None:
    with pytest.raises(ValidationError):
        Settings.from_env({name: value})


@pytest.mark.parametrize("value", ["-5", "NaN", "lots"])
def test_money_limits_must_be_finite_and_non_negative(value: str) -> None:
    with pytest.raises(MoneyError):
        Settings.from_env({"FAILCLOSED_DAILY_CAP_USD_PER_PROVIDER": value})
