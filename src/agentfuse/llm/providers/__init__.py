"""LLM providers: the interface and a scriptable fake.

Real adapters (``openrouter``, ``anthropic``) are imported from their own modules.
"""

from agentfuse.llm.providers.base import Provider
from agentfuse.llm.providers.fake import FakeFailure, FakeHang, FakeProvider, FakeReply

__all__ = ["FakeFailure", "FakeHang", "FakeProvider", "FakeReply", "Provider"]
