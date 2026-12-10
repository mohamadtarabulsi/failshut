"""Runtime settings, read from the environment.

Limits are illustrative, not production; an unknown ``AGENTFUSE_*`` name stops start-up.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from agentfuse.core.decimal_money import MoneyError, to_non_negative_money

ENV_PREFIX = "AGENTFUSE_"
DEFAULT_APP_ROLE = "agentfuse_app"
"""The role tenant reads run as when ``AGENTFUSE_DB_APP_ROLE`` is not set."""
# Upper bounds (illustrative) so a typo like 1e308 cannot mean "wait forever".
MAX_TIMEOUT_S = 3600.0
MAX_WINDOW_S = 86_400.0
# Extra AGENTFUSE_* names that no field reads.
OTHER_ENV_NAMES: frozenset[str] = frozenset(
    {
        # Enables the hosted-model adapter.
        "AGENTFUSE_ANTHROPIC_ENABLED",
    }
)
# Test-suite connections; .env.example sets them for every container.
OTHER_ENV_PREFIXES: tuple[str, ...] = ("AGENTFUSE_TEST_",)


class UnknownSettingError(ValueError):
    """``AGENTFUSE_*`` environment variables that no setting reads (usually a misspelling)."""

    def __init__(self, names: list[str]) -> None:
        """Record the offending names.

        Args:
            names: The unknown variable names, sorted.
        """
        super().__init__(f"unknown {ENV_PREFIX}* environment variables: {', '.join(names)}")
        self.names = names


class MissingSettingError(ValueError):
    """Settings that have no default were not given (their variables are unset or empty)."""

    def __init__(self, names: list[str]) -> None:
        """Record the missing names.

        Args:
            names: The variable names, in the order asked for.
        """
        super().__init__(f"{', '.join(names)} not set: there is no default, so name the store explicitly")
        self.names = names


class Settings(BaseModel):
    """Process configuration. Limits are illustrative, not production.

    To change a field, build new settings: ``model_copy(update=...)`` skips validation.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    # No default: empty means unset, and require() refuses it.
    database_url: str = ""
    redis_url: str = ""
    # Redis key namespace, shared by every process of one deployment.
    redis_key_prefix: str = Field(default="agentfuse", pattern=r"^[A-Za-z0-9][A-Za-z0-9:_.-]{0,63}$")
    # Tenant-read role; roles are cluster-wide, so use one per deployment.
    db_app_role: str = Field(default=DEFAULT_APP_ROLE, pattern=r"^[a-z_][a-z0-9_]{0,62}$")

    # Timeouts (seconds) on every outbound call.
    db_connect_timeout_s: float = Field(default=5.0, gt=0, le=MAX_TIMEOUT_S)
    db_statement_timeout_s: float = Field(default=5.0, gt=0, le=MAX_TIMEOUT_S)
    db_acquire_timeout_s: float = Field(default=5.0, gt=0, le=MAX_TIMEOUT_S)
    redis_socket_timeout_s: float = Field(default=1.0, gt=0, le=MAX_TIMEOUT_S)
    redis_connect_timeout_s: float = Field(default=1.0, gt=0, le=MAX_TIMEOUT_S)
    provider_timeout_s: float = Field(default=30.0, gt=0, le=MAX_TIMEOUT_S)

    # Circuit breaker (illustrative, not production).
    breaker_failure_threshold: int = Field(default=5, gt=0)
    breaker_window_s: float = Field(default=60.0, gt=0, le=MAX_WINDOW_S)
    breaker_cooldown_s: float = Field(default=30.0, gt=0, le=MAX_WINDOW_S)
    breaker_telemetry_queue: int = Field(default=1024, gt=0)

    # Spend limits in USD (illustrative, not production).
    daily_cap_usd_per_provider: Decimal = Field(default=Decimal("25"), ge=0)
    global_monthly_cap_usd: Decimal = Field(default=Decimal("500"), ge=0)
    tier_monthly_budget_usd: Decimal = Field(default=Decimal("200"), ge=0)

    # Demo gateway bind address.
    gateway_host: str = "127.0.0.1"
    gateway_port: int = Field(default=8080, gt=0, lt=65536)

    # MCP server (illustrative, not production).
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(default=8765, gt=0, lt=65536)
    mcp_issuer: str = "agentfuse-demo-issuer"
    mcp_audience: str = "agentfuse-mcp"
    mcp_max_body_bytes: int = Field(default=65_536, gt=0)
    mcp_tool_timeout_s: float = Field(default=5.0, gt=0, le=MAX_TIMEOUT_S)
    mcp_token_max_lifetime_s: int = Field(default=3600, gt=0)
    max_loss_limit_usd: Decimal = Field(default=Decimal("25000"), ge=0)
    # Token keys: the issuer's PUBLIC key PEM file or a JWKS URL, not both.
    mcp_public_key_file: str = ""
    mcp_jwks_url: str = ""
    mcp_jwks_timeout_s: float = Field(default=5.0, gt=0, le=MAX_TIMEOUT_S)
    # Accepted signature algorithms, comma separated; asymmetric only.
    mcp_algorithms: str = "RS256"
    # Tenant claim name, and the full-match pattern for tenant ids.
    mcp_tenant_claim: str = Field(default="sub", min_length=1)
    mcp_tenant_pattern: str = Field(default="[A-Z][A-Z0-9-]{2,63}", min_length=1)
    # RFC 9728 metadata, published when the resource URL is set.
    mcp_resource_url: str = ""
    mcp_authorization_servers: str = ""
    # Accepted ``Host`` headers, comma separated (DNS-rebinding protection).
    mcp_allowed_hosts: str = "127.0.0.1:*,localhost:*"

    # Kill switch clear phrase (illustrative, not production).
    kill_switch_confirmation: str = Field(
        default="I confirm the cause is fixed and it is safe to resume", min_length=8, pattern=r"\S"
    )
    # Spend cap clear phrase (illustrative, not production).
    spend_cap_confirmation: str = Field(
        default="I confirm the budget is reviewed and it is safe to spend again", min_length=8, pattern=r"\S"
    )

    def require(self, *fields: str) -> None:
        """Refuse unless every named setting is set and non-empty.

        Args:
            *fields: Field names, such as ``"database_url"`` and ``"redis_url"``.

        Raises:
            MissingSettingError: Names each ``AGENTFUSE_*`` variable that is unset or empty.
            KeyError: A name is not a setting.
        """
        unknown = [name for name in fields if name not in type(self).model_fields]
        if unknown:
            raise KeyError(f"not a setting: {', '.join(unknown)}")
        missing = [ENV_PREFIX + name.upper() for name in fields if not str(getattr(self, name)).strip()]
        if missing:
            raise MissingSettingError(missing)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        """Build settings from ``AGENTFUSE_*`` environment variables.

        Args:
            environ: Mapping to read; defaults to ``os.environ``.

        Returns:
            Validated settings.

        Raises:
            UnknownSettingError: An ``AGENTFUSE_*`` variable matches no setting.
            MoneyError: A money setting is not a finite, non-negative amount.
            pydantic.ValidationError: Any other setting is invalid.
        """
        env = os.environ if environ is None else environ
        known = {ENV_PREFIX + name.upper() for name in cls.model_fields} | OTHER_ENV_NAMES
        unknown = sorted(
            name
            for name in env
            if name.startswith(ENV_PREFIX) and name not in known and not name.startswith(OTHER_ENV_PREFIXES)
        )
        if unknown:
            raise UnknownSettingError(unknown)
        values: dict[str, object] = {}
        for name, field in cls.model_fields.items():
            raw = env.get(ENV_PREFIX + name.upper())
            if raw is None:
                continue
            values[name] = _money(name, raw) if field.annotation is Decimal else raw
        return cls.model_validate(values)


def _money(name: str, raw: str) -> Decimal:
    try:
        return to_non_negative_money(raw)
    except MoneyError as exc:
        raise MoneyError(f"{ENV_PREFIX}{name.upper()}: {exc}") from exc
