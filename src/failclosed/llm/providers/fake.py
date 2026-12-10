"""A scriptable provider for tests and the demo. No network, no keys.

Per model you can queue one-shot outcomes (:class:`FakeReply`, :class:`FakeFailure`,
:class:`FakeHang`) or set a standing outage that fails every call until cleared.
Token usage is deterministic (about four characters per token) so costs are
reproducible to the last decimal place.
"""

from __future__ import annotations

import asyncio
import math
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import NoReturn

from failclosed.llm.errors import ProviderError, ProviderTimeoutError
from failclosed.llm.types import ProviderRequest, ProviderResponse, Usage


def estimate_tokens(text: str) -> int:
    """Deterministic token estimate: one token per four characters, at least one.

    Args:
        text: Any text.

    Returns:
        The estimated token count.
    """
    return max(1, math.ceil(len(text) / 4))


def request_input_tokens(request: ProviderRequest) -> int:
    """Estimate input tokens for a whole provider request.

    Args:
        request: The request.

    Returns:
        Estimated input tokens across system blocks and messages.
    """
    system = sum(estimate_tokens(block["text"]) for block in request.system)
    return system + sum(estimate_tokens(m.content) for m in request.messages)


async def _hang() -> NoReturn:
    await asyncio.Event().wait()
    raise ProviderTimeoutError("hang ended without a timeout")  # pragma: no cover


@dataclass(frozen=True)
class FakeReply:
    """A successful completion."""

    text: str = "ok"
    output_tokens: int | None = None
    latency_s: float = 0.0
    cache_read_tokens: int = 0


@dataclass(frozen=True)
class FakeFailure:
    """Raise ``error`` after ``latency_s``."""

    error: ProviderError
    latency_s: float = 0.0


@dataclass(frozen=True)
class FakeHang:
    """Never answer; the request's timeout fires."""


FakeStep = FakeReply | FakeFailure | FakeHang


class FakeProvider:
    """Scriptable provider. Records every request it receives in :attr:`calls`."""

    def __init__(self, name: str = "fake", *, default: FakeReply | None = None) -> None:
        """Create the provider.

        Args:
            name: Provider name (daily caps are keyed on it).
            default: Outcome when nothing is queued and no outage is set.
        """
        self._name = name
        self._default = default or FakeReply()
        self._queues: dict[str, deque[FakeStep]] = defaultdict(deque)
        self._outages: dict[str, ProviderError] = {}
        self.calls: list[ProviderRequest] = []

    @property
    def name(self) -> str:
        """Provider name."""
        return self._name

    def script(self, model: str, *steps: FakeStep) -> None:
        """Queue one-shot outcomes for ``model``, used in order before the default.

        Args:
            model: Model name.
            *steps: Outcomes to queue.
        """
        self._queues[model].extend(steps)

    def set_outage(self, model: str, error: ProviderError | None) -> None:
        """Fail every call to ``model`` with ``error`` until called again with ``None``.

        Args:
            model: Model name.
            error: The error to raise, or ``None`` to end the outage.
        """
        if error is None:
            self._outages.pop(model, None)
        else:
            self._outages[model] = error

    def calls_for(self, model: str) -> list[ProviderRequest]:
        """Requests received for ``model``.

        Args:
            model: Model name.

        Returns:
            The matching requests, oldest first.
        """
        return [call for call in self.calls if call.model == model]

    async def complete(self, request: ProviderRequest) -> ProviderResponse:
        """Run the next scripted outcome for the request's model.

        Args:
            request: The provider request.

        Returns:
            A deterministic response.

        Raises:
            ProviderError: As scripted, or :class:`ProviderTimeoutError` on a hang.
        """
        self.calls.append(request)
        step = self._next_step(request.model)
        try:
            async with asyncio.timeout(request.timeout_s):
                return await self._run(step, request)
        except TimeoutError as exc:
            raise ProviderTimeoutError(f"{request.model} did not answer in {request.timeout_s}s") from exc

    def _next_step(self, model: str) -> FakeStep:
        outage = self._outages.get(model)
        if outage is not None:
            return FakeFailure(outage)
        queue = self._queues.get(model)
        if queue:
            return queue.popleft()
        return self._default

    async def _run(self, step: FakeStep, request: ProviderRequest) -> ProviderResponse:
        if isinstance(step, FakeHang):
            await _hang()
        if step.latency_s:
            await asyncio.sleep(step.latency_s)
        if isinstance(step, FakeFailure):
            raise step.error
        output = step.output_tokens if step.output_tokens is not None else estimate_tokens(step.text)
        usage = Usage(
            input_tokens=request_input_tokens(request),
            output_tokens=min(output, request.max_output_tokens),
            cache_read_tokens=step.cache_read_tokens,
        )
        return ProviderResponse(text=step.text, usage=usage, model=request.model)
