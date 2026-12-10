"""The provider interface: ``complete(request) -> response``."""

from __future__ import annotations

from typing import Protocol

from failclosed.llm.types import ProviderRequest, ProviderResponse


class Provider(Protocol):
    """An LLM backend.

    Implementations must raise a :class:`~failclosed.llm.errors.ProviderError` subclass
    for every failure, and must honour ``request.timeout_s``.
    """

    @property
    def name(self) -> str:
        """Provider name used for daily caps and the ledger."""
        ...

    async def complete(self, request: ProviderRequest) -> ProviderResponse:
        """Run one completion.

        Args:
            request: The scrubbed, cache-shaped request.

        Returns:
            Text plus token usage.
        """
        ...
