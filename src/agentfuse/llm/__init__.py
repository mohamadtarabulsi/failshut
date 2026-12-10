"""LLM gateway with fail-closed cost control.

Pipeline for every call::

    spend flag -> PII scrub -> cache guard -> breaker -> daily cap -> spend flag
      -> provider -> ledger -> budget alerts -> spend-cap evaluation

Start with :func:`build_gateway` or :func:`create_gateway`.
"""

from __future__ import annotations

from agentfuse.llm.cache_guard import (
    StaticBlockRegistry,
)
from agentfuse.llm.errors import (
    BreakerOpenError,
    CacheGuardError,
    DailyCapReachedError,
    DailyCapUnavailableError,
    DuplicateRequestError,
    GatewayClosedError,
    GatewayRefusedError,
    LedgerUnavailableError,
    MonthlyCapReachedError,
    NoModelAvailableError,
    ProviderConnectionLostError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRefusalError,
    ProviderRejectedAfterStartError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderValidationError,
    SpendCapEngagedError,
    SpendFlagUnavailableError,
    UnknownTierError,
)
from agentfuse.llm.gateway import (
    Gateway,
)
from agentfuse.llm.pricing import (
    LongContextPrice,
    ModelPrice,
)
from agentfuse.llm.providers.base import (
    Provider,
)
from agentfuse.llm.router import (
    ModelSpec,
)
from agentfuse.llm.stack import (
    GatewayLimits,
    GatewayService,
    GatewayStack,
    build_gateway,
    create_gateway,
)
from agentfuse.llm.types import (
    GatewayResponse,
    LLMRequest,
    Message,
    ProviderRequest,
    ProviderResponse,
    Usage,
)

__all__ = [
    "BreakerOpenError",
    "CacheGuardError",
    "DailyCapReachedError",
    "DailyCapUnavailableError",
    "DuplicateRequestError",
    "Gateway",
    "GatewayClosedError",
    "GatewayLimits",
    "GatewayRefusedError",
    "GatewayResponse",
    "GatewayService",
    "GatewayStack",
    "LLMRequest",
    "LedgerUnavailableError",
    "LongContextPrice",
    "Message",
    "ModelPrice",
    "ModelSpec",
    "MonthlyCapReachedError",
    "NoModelAvailableError",
    "Provider",
    "ProviderConnectionLostError",
    "ProviderError",
    "ProviderRateLimitedError",
    "ProviderRefusalError",
    "ProviderRejectedAfterStartError",
    "ProviderRequest",
    "ProviderResponse",
    "ProviderTimeoutError",
    "ProviderUnavailableError",
    "ProviderValidationError",
    "SpendCapEngagedError",
    "SpendFlagUnavailableError",
    "StaticBlockRegistry",
    "UnknownTierError",
    "Usage",
    "build_gateway",
    "create_gateway",
]
