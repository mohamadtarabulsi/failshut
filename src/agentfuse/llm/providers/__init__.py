"""LLM providers: the interface and a scriptable fake.

The adapters for real backends are imported from their modules, so importing the gateway
pulls in no vendor SDK: ``agentfuse.llm.providers.openrouter`` (any model OpenRouter lists)
and ``agentfuse.llm.providers.anthropic`` (needs the ``anthropic`` extra).
"""

from agentfuse.llm.providers.base import Provider
from agentfuse.llm.providers.fake import FakeFailure, FakeHang, FakeProvider, FakeReply

__all__ = ["FakeFailure", "FakeHang", "FakeProvider", "FakeReply", "Provider"]
