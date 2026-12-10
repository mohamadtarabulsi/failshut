"""Gateway refusals and provider failures.

Refusals (:class:`GatewayRefusedError`) are the gateway saying no before or instead of
spending money. Provider errors (:class:`ProviderError`) are the upstream failing.
Each provider error declares whether it is retryable on another model and whether
the provider may have billed for it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from failclosed.llm.types import Usage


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


class MonthlyCapReachedError(GatewayRefusedError):
    """The month cannot pay for this attempt's worst case without passing the monthly cap."""

    reason = "monthly_cap_exceeded"

    def __init__(self, message: str, *, cap_reached: bool) -> None:
        """Create the error.

        Args:
            message: What was refused.
            cap_reached: The month's settled spend alone leaves no room for this attempt,
                which could otherwise fit under the cap. ``False`` when it was only crowded
                out by attempts still in flight (they may settle lower), or when its worst
                case is larger than the whole cap (it could never run).
        """
        super().__init__(message)
        self.cap_reached = cap_reached


class DuplicateRequestError(GatewayRefusedError):
    """The request id belongs to an earlier call that billed or may have billed.

    One request id is one billable request: a retry, a replayed message or a duplicate
    delivery is refused before any provider is called. Use a new request id to ask again.
    """

    reason = "duplicate_request"

    def __init__(self, request_id: str) -> None:
        """Create the error.

        Args:
            request_id: The reused id.
        """
        super().__init__(f"request id {request_id!r} was already used by a call that may have billed")
        self.request_id = request_id


class LedgerUnavailableError(GatewayRefusedError):
    """The ledger row could not be written before the call, so the call is not made."""

    reason = "ledger_unavailable"


class DailyCapUnavailableError(GatewayRefusedError):
    """The daily-cap counter could not be read, so the call is refused."""

    reason = "daily_cap_unavailable"


class SpendCapEngagedError(GatewayRefusedError):
    """The global spend-cap flag is set. Only an operator can clear it."""

    reason = "spend_cap_engaged"


class SpendFlagUnavailableError(GatewayRefusedError):
    """The spend-cap flag could not be read, so the call is refused."""

    reason = "spend_flag_unavailable"


class GatewayClosedError(GatewayRefusedError):
    """The gateway is shutting down (:meth:`~failclosed.llm.gateway.Gateway.drain` was called).

    It takes no new calls; calls already in flight finish, with their bookkeeping.
    """

    reason = "gateway_closed"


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
    """An upstream provider failed.

    ``usage`` is set when the provider reported what it billed for the failed call (a
    refusal that consumed tokens, for example): the gateway then records that exact cost.
    """

    retryable: ClassVar[bool] = False
    """Whether another model may be tried for the same request."""
    billing_ambiguous: ClassVar[bool] = False
    """Whether the provider may have billed even though the call failed."""

    def __init__(self, *args: object, usage: Usage | None = None) -> None:
        """Create the error.

        Args:
            *args: The message, as for any exception.
            usage: What the provider reported billing for this call, if anything.
        """
        super().__init__(*args)
        self.usage = usage


class ProviderTimeoutError(ProviderError):
    """The provider did not answer in time. It may still have billed."""

    retryable = True
    billing_ambiguous = True


class ProviderRateLimitedError(ProviderError):
    """The provider rate-limited the request."""

    retryable = True


class ProviderUnavailableError(ProviderError):
    """The provider is down or overloaded (5xx, connection refused) and did not run the call."""

    retryable = True


class ProviderConnectionLostError(ProviderUnavailableError):
    """The connection failed after the request may have been sent. It may have billed."""

    billing_ambiguous = True


class ProviderValidationError(ProviderError):
    """The provider rejected the request as malformed. Says nothing about provider health."""


class ProviderRefusalError(ProviderError):
    """The model declined to answer. Says nothing about provider health.

    A refusal can still be billed: an adapter that knows the usage passes it as ``usage``.
    Without it the gateway cannot know, so the attempt is recorded at its worst case.
    """

    billing_ambiguous = True


HEALTH_NEUTRAL_ERRORS: tuple[type[ProviderError], ...] = (ProviderValidationError, ProviderRefusalError)
"""Errors that say nothing about upstream health: breakers should ignore them."""
