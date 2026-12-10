"""LLM gateway with fail-closed cost control.

Pipeline for every call::

    spend flag (fast refusal)
      -> PII scrub -> cache guard -> breaker -> daily cap -> spend flag (re-check)
      -> provider -> ledger -> budget alerts -> spend-cap evaluation

Start with :func:`build_gateway` (connections you own) or :func:`create_gateway`
(connections opened from settings). Every name below is also importable from the module
that defines it.
"""

from __future__ import annotations

from failclosed.llm.cache_guard import (
    StaticBlockRegistry,
)
from failclosed.llm.errors import (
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
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderValidationError,
    SpendCapEngagedError,
    SpendFlagUnavailableError,
    UnknownTierError,
)
from failclosed.llm.gateway import (
    Gateway,
)
from failclosed.llm.pricing import (
    LongContextPrice,
    ModelPrice,
)
from failclosed.llm.providers.base import (
    Provider,
)
from failclosed.llm.router import (
    ModelSpec,
)
from failclosed.llm.stack import (
    GatewayLimits,
    GatewayService,
    GatewayStack,
    build_gateway,
    create_gateway,
)
from failclosed.llm.types import (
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
