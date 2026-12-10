"""Request and response models for the gateway and its providers."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field


class CacheControl(TypedDict):
    """Anthropic-style prompt-cache marker."""

    type: Literal["ephemeral"]


class SystemBlock(TypedDict):
    """One system text block, in the shape the Anthropic Messages API accepts."""

    type: Literal["text"]
    text: str
    cache_control: NotRequired[CacheControl]


class Message(BaseModel):
    """One conversation turn; live per-call data goes here, not in the cached prefix."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["user", "assistant"]
    # Size bounds here and in LLMRequest are illustrative, not production.
    content: str = Field(max_length=200_000)


class LLMRequest(BaseModel):
    """What a caller asks the gateway for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str = Field(default_factory=lambda: str(uuid.uuid4()), pattern=r"^[A-Za-z0-9._:-]{8,128}$")
    """One id per billable request; reuse is refused."""
    tier: str = Field(min_length=1, max_length=64)
    static_blocks: tuple[str, ...] = ()
    """Names of declared static blocks that form the cached prefix, in order."""
    messages: tuple[Message, ...] = Field(min_length=1)
    max_output_tokens: int = Field(gt=0, le=64_000)


class Usage(BaseModel):
    """Token counts reported by a provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)


class ProviderRequest(BaseModel):
    """What the gateway sends a provider after scrubbing and cache shaping."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    model: str
    system: tuple[SystemBlock, ...]
    messages: tuple[Message, ...]
    max_output_tokens: int = Field(gt=0)
    timeout_s: float = Field(gt=0)


class ProviderResponse(BaseModel):
    """What a provider returns."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    usage: Usage
    model: str
    billed_usd: Decimal | None = Field(default=None, ge=0)
    """Provider-reported charge, if any; the gateway records the higher of this and price."""


class GatewayResponse(BaseModel):
    """What the gateway returns to its caller."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    tier: str
    model: str
    provider: str
    text: str
    usage: Usage
    cost_usd: Decimal
    prefix_sha256: str | None
    pii_redactions: int
    attempts: tuple[tuple[str, str], ...]
    """``(model, outcome)`` for every model tried, in order."""
