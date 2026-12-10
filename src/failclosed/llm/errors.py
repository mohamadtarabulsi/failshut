"""Gateway refusals and provider failures.

Refusals (:class:`GatewayRefusedError`) are the gateway saying no before or instead of
spending money. Provider errors (:class:`ProviderError`) are the upstream failing.
Each provider error declares whether it is retryable on another model and whether
the provider may have billed for it.
"""

from __future__ import annotations

from typing import ClassVar


class GatewayRefusedError(Exception):
    """The gateway refused the call. ``reason`` is a stable machine-readable code."""

    reason: ClassVar[str] = "refused"


class BreakerOpenError(GatewayRefusedError):
    """The model's circuit breaker is open (or a half-open probe is already in flight)."""

    reason = "breaker_open"

    def __init__(self, breaker_key: str) -> None:
        """Create the error.

        Args:
            breaker_key: The breaker (model) that refused.
        """
        super().__init__(f"circuit open for {breaker_key}")
        self.breaker_key = breaker_key


class DailyCapReachedError(GatewayRefusedError):
    """The provider's daily cap would be exceeded by this call's worst-case cost."""

    reason = "daily_cap_exceeded"


class DailyCapUnavailableError(GatewayRefusedError):
    """The daily-cap counter could not be read, so the call is refused."""

    reason = "daily_cap_unavailable"


class SpendCapEngagedError(GatewayRefusedError):
    """The global spend-cap flag is set. Only an operator can clear it."""

    reason = "spend_cap_engaged"


class SpendFlagUnavailableError(GatewayRefusedError):
    """The spend-cap flag could not be read, so the call is refused."""

    reason = "spend_flag_unavailable"


class CacheGuardError(GatewayRefusedError):
    """A cached prompt prefix would contain live data, PII or undeclared text."""

    reason = "cache_guard"


class UnknownTierError(GatewayRefusedError):
    """The request names a tier that is not configured."""

    reason = "unknown_tier"


class NoModelAvailableError(GatewayRefusedError):
    """Every model in the tier refused or failed."""

    reason = "no_model_available"

    def __init__(self, tier: str, attempts: list[tuple[str, str]]) -> None:
        """Create the error.

        Args:
            tier: The requested tier.
            attempts: ``(model, reason)`` pairs, in the order tried.
        """
        detail = ", ".join(f"{model}:{why}" for model, why in attempts) or "no models"
        super().__init__(f"no model available for tier {tier!r} ({detail})")
        self.tier = tier
        self.attempts = attempts


class ProviderError(Exception):
    """An upstream provider failed."""

    retryable: ClassVar[bool] = False
    """Whether another model may be tried for the same request."""
    billing_ambiguous: ClassVar[bool] = False
    """Whether the provider may have billed even though the call failed."""


class ProviderTimeoutError(ProviderError):
    """The provider did not answer in time. It may still have billed."""

    retryable = True
    billing_ambiguous = True


class ProviderRateLimitedError(ProviderError):
    """The provider rate-limited the request."""

    retryable = True


class ProviderUnavailableError(ProviderError):
    """The provider is down or overloaded (5xx, connection refused)."""

    retryable = True


class ProviderValidationError(ProviderError):
    """The provider rejected the request as malformed. Says nothing about provider health."""


class ProviderRefusalError(ProviderError):
    """The model declined to answer. Says nothing about provider health."""


HEALTH_NEUTRAL_ERRORS: tuple[type[ProviderError], ...] = (ProviderValidationError, ProviderRefusalError)
"""Errors that say nothing about upstream health: breakers should ignore them."""
