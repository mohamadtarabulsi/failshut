"""Runtime settings, read from the environment.

Every limit here is an EXAMPLE value: illustrative, not production. They exist so the
demo and tests have numbers to trip; a real deployment sets its own through the
environment (see ``.env.example``).

Every ``FAILCLOSED_*`` variable must mean something: :meth:`Settings.from_env` refuses
names that match no field, so a misspelled cap (``FAILCLOSED_DAILY_CAP_USD``) stops
start-up instead of leaving the default in force. The only other names it accepts are
:data:`OTHER_ENV_NAMES` and anything starting with :data:`OTHER_ENV_PREFIXES`.

The database and Redis URLs have no default: a process that forgot to set them would
otherwise reach some other store on localhost and report success. Whatever opens a
store calls :meth:`Settings.require` first.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from failclosed.core.decimal_money import MoneyError, to_non_negative_money

ENV_PREFIX = "FAILCLOSED_"
DEFAULT_APP_ROLE = "failclosed_app"
"""The role tenant reads run as when ``FAILCLOSED_DB_APP_ROLE`` is not set."""
# Upper bounds (illustrative) that keep a typo such as 1e308 from meaning "wait forever": a
# hung call would hold its spend reservation and the breaker's half-open probe slot.
MAX_TIMEOUT_S = 3600.0
MAX_WINDOW_S = 86_400.0
# FAILCLOSED_* names accepted besides the ones the Settings fields read.
OTHER_ENV_NAMES: frozenset[str] = frozenset(
    {
        # Turns on the hosted-model adapter (failclosed.llm.providers.anthropic).
        "FAILCLOSED_ANTHROPIC_ENABLED",
    }
)
# The test suite's own connections (FAILCLOSED_TEST_DATABASE_URL, FAILCLOSED_TEST_REDIS_URL);
# .env.example sets them, and docker compose passes .env to the app containers.
OTHER_ENV_PREFIXES: tuple[str, ...] = ("FAILCLOSED_TEST_",)


class UnknownSettingError(ValueError):
    """``FAILCLOSED_*`` environment variables that no setting reads (usually a misspelling)."""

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

    Float settings refuse infinity and NaN; timeouts refuse more than
    :data:`MAX_TIMEOUT_S` and the breaker's window and cooldown more than
    :data:`MAX_WINDOW_S`. Money settings refuse negative amounts, and confirmation
    phrases blank ones. All of this holds whether the settings come from the environment
    or are constructed directly (``Settings(...)``, ``Settings.model_validate``). Pydantic's
    ``model_copy(update=...)`` and ``model_construct`` skip validation: to change a field
    of existing settings, build new ones, ``Settings(**{**settings.model_dump(), ...})``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    # Where the stores are. No default: empty means "not set", and :meth:`require` refuses it.
    database_url: str = ""
    redis_url: str = ""
    # Namespace for every Redis key; all processes of one deployment must share it.
    redis_key_prefix: str = Field(default="failclosed", pattern=r"^[A-Za-z0-9][A-Za-z0-9:_.-]{0,63}$")
    # The NOLOGIN role tenant reads run as, made by the migrations. Roles are cluster-wide
    # and every member of this one can read the tenant tables of each database that granted
    # it, so deployments that share a Postgres cluster must not share it.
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

    # The demo gateway service's bind address.
    gateway_host: str = "127.0.0.1"
    gateway_port: int = Field(default=8080, gt=0, lt=65536)

    # MCP server (illustrative, not production).
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(default=8765, gt=0, lt=65536)
    mcp_issuer: str = "failclosed-demo-issuer"
    mcp_audience: str = "failclosed-mcp"
    mcp_max_body_bytes: int = Field(default=65_536, gt=0)
    mcp_tool_timeout_s: float = Field(default=5.0, gt=0, le=MAX_TIMEOUT_S)
    mcp_token_max_lifetime_s: int = Field(default=3600, gt=0)
    max_loss_limit_usd: Decimal = Field(default=Decimal("25000"), ge=0)
    # Where token signing keys come from: a PEM file holding the issuer's PUBLIC key (the
    # private key never reaches the server), or an identity provider's JWKS URL. One of them.
    mcp_public_key_file: str = ""
    mcp_jwks_url: str = ""
    mcp_jwks_timeout_s: float = Field(default=5.0, gt=0, le=MAX_TIMEOUT_S)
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

    # Kill switch: the exact phrase an operator types to clear it; it must not be blank.
    # Default and minimum length are illustrative, not production: set your own.
    kill_switch_confirmation: str = Field(
        default="I confirm the cause is fixed and it is safe to resume", min_length=8, pattern=r"\S"
    )
    # Global spend cap: the exact phrase an operator types to clear it. A separate phrase,
    # so the kill switch's cannot resume spending by habit; it must not be blank. Default
    # and minimum length are illustrative, not production: set your own.
    spend_cap_confirmation: str = Field(
        default="I confirm the budget is reviewed and it is safe to spend again", min_length=8, pattern=r"\S"
    )

    def require(self, *fields: str) -> None:
        """Refuse unless every named setting is set and non-empty.

        Args:
            *fields: Field names, such as ``"database_url"`` and ``"redis_url"``.

        Raises:
            MissingSettingError: Names each ``FAILCLOSED_*`` variable that is unset or empty.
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
        """Build settings from ``FAILCLOSED_*`` environment variables.

        Args:
            environ: Mapping to read; defaults to ``os.environ``.

        Returns:
            Validated settings.

        Raises:
            UnknownSettingError: A ``FAILCLOSED_*`` variable matches no setting and is not
                one of :data:`OTHER_ENV_NAMES` or :data:`OTHER_ENV_PREFIXES`.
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
