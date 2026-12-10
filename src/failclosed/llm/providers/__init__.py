"""LLM providers: the interface, a scriptable fake, and an optional Anthropic adapter."""

from failclosed.llm.providers.base import Provider
from failclosed.llm.providers.fake import FakeFailure, FakeHang, FakeProvider, FakeReply

__all__ = ["FakeFailure", "FakeHang", "FakeProvider", "FakeReply", "Provider"]
