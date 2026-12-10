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

    # Optional real provider.
    anthropic_enabled: bool = False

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
            if field.annotation is Decimal:
                values[name] = to_non_negative_money(raw)
            elif field.annotation is bool:
                values[name] = raw.strip().lower() in {"1", "true", "yes", "on"}
            else:
                values[name] = raw
        return cls.model_validate(values)
