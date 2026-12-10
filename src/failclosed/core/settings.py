"""Runtime settings, read from the environment.

Every limit here is an EXAMPLE value: illustrative, not production. They exist so the
demo and tests have numbers to trip; a real deployment sets its own through the
environment (see ``.env.example``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from failclosed.core.decimal_money import to_non_negative_money


class Settings(BaseModel):
    """Process configuration. Limits are illustrative, not production."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    database_url: str = "postgresql://failclosed:failclosed@localhost:5432/failclosed"
    redis_url: str = "redis://localhost:6379/0"
    # Namespace for every Redis key; all processes of one deployment must share it.
    redis_key_prefix: str = Field(default="failclosed", pattern=r"^[A-Za-z0-9][A-Za-z0-9:_.-]{0,63}$")

    # Timeouts (seconds) on every outbound call.
    db_connect_timeout_s: float = Field(default=5.0, gt=0)
    db_statement_timeout_s: float = Field(default=5.0, gt=0)
    db_acquire_timeout_s: float = Field(default=5.0, gt=0)
    redis_socket_timeout_s: float = Field(default=1.0, gt=0)
    redis_connect_timeout_s: float = Field(default=1.0, gt=0)
    provider_timeout_s: float = Field(default=30.0, gt=0)

    # Circuit breaker (illustrative, not production).
    breaker_failure_threshold: int = Field(default=5, gt=0)
    breaker_window_s: float = Field(default=60.0, gt=0)
    breaker_cooldown_s: float = Field(default=30.0, gt=0)
    breaker_telemetry_queue: int = Field(default=1024, gt=0)

    # Spend limits in USD (illustrative, not production).
    daily_cap_usd_per_provider: Decimal = Decimal("25")
    global_monthly_cap_usd: Decimal = Decimal("500")
    tier_monthly_budget_usd: Decimal = Decimal("200")

    # The demo gateway service's bind address.
    gateway_host: str = "127.0.0.1"
    gateway_port: int = Field(default=8080, gt=0, lt=65536)

    # MCP server (illustrative, not production).
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(default=8765, gt=0, lt=65536)
    mcp_issuer: str = "failclosed-demo-issuer"
    mcp_audience: str = "failclosed-mcp"
    mcp_max_body_bytes: int = Field(default=65_536, gt=0)
    mcp_tool_timeout_s: float = Field(default=5.0, gt=0)
    mcp_token_max_lifetime_s: int = Field(default=3600, gt=0)
    max_loss_limit_usd: Decimal = Decimal("25000")
    # Where token signing keys come from: a PEM file holding the issuer's PUBLIC key (the
    # private key never reaches the server), or an identity provider's JWKS URL. One of them.
    mcp_public_key_file: str = ""
    mcp_jwks_url: str = ""
    mcp_jwks_timeout_s: float = Field(default=5.0, gt=0)
    # Accepted signature algorithms, comma separated; asymmetric only.
    mcp_algorithms: str = "RS256"
    # The token claim naming the tenant, and the pattern a tenant id must match in full.
    mcp_tenant_claim: str = Field(default="sub", min_length=1)
    mcp_tenant_pattern: str = Field(default="[A-Z][A-Z0-9-]{2,63}", min_length=1)
    # OAuth protected-resource metadata (RFC 9728), published when the resource URL is set:
    # this server's canonical URL and the authorization servers' issuer URLs, comma separated.
    mcp_resource_url: str = ""
    mcp_authorization_servers: str = ""
    # Accepted ``Host`` headers, comma separated (DNS-rebinding protection).
    mcp_allowed_hosts: str = "127.0.0.1:*,localhost:*"

    # Kill switch: the exact phrase an operator types to clear it.
    kill_switch_confirmation: str = Field(
        default="I confirm the cause is fixed and it is safe to resume", min_length=8
    )
    # Global spend cap: the exact phrase an operator types to clear it. A separate phrase,
    # so the kill switch's cannot resume spending by habit; it must not be blank. Default
    # and minimum length are illustrative, not production: set your own.
    spend_cap_confirmation: str = Field(
        default="I confirm the budget is reviewed and it is safe to spend again", min_length=8, pattern=r"\S"
    )

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        """Build settings from ``FAILCLOSED_*`` environment variables.

        Args:
            environ: Mapping to read; defaults to ``os.environ``.

        Returns:
            Validated settings.
        """
        env = os.environ if environ is None else environ
        prefix = "FAILCLOSED_"
        values: dict[str, object] = {}
        for name, field in cls.model_fields.items():
            raw = env.get(prefix + name.upper())
            if raw is None:
                continue
            values[name] = to_non_negative_money(raw) if field.annotation is Decimal else raw
        return cls.model_validate(values)
