"""A locked-down MCP server: the server verifies every token itself and trusts no argument.

Start with :func:`create_mcp_app` (from settings) or :func:`build_app` (from parts). Add
your own tools as :class:`ToolSpec` entries, each with its own scope.
"""

from __future__ import annotations

from agentfuse.mcp.app import (
    McpService,
    create_mcp_app,
)
from agentfuse.mcp.auth import (
    AuthError,
    Claims,
    JwksKeys,
    SigningKeys,
    StaticKey,
    TokenVerifier,
)
from agentfuse.mcp.guard import (
    ProtectedResource,
)
from agentfuse.mcp.market import (
    MarketData,
    Quote,
    UnknownSymbolError,
)
from agentfuse.mcp.repository import (
    RowSecurityOffError,
    TenantBook,
    TenantRepository,
    UnknownTenantError,
)
from agentfuse.mcp.server import (
    DEFAULT_INSTRUCTIONS,
    ServerDeps,
    build_app,
    build_server,
)
from agentfuse.mcp.tenancy import (
    current_tenant,
)
from agentfuse.mcp.tools import (
    BUILTIN_SCOPES,
    TOOLS,
    TenantBookSource,
    ToolDeps,
    ToolOutput,
    ToolSpec,
    money_text,
)

__all__ = [
    "BUILTIN_SCOPES",
    "DEFAULT_INSTRUCTIONS",
    "TOOLS",
    "AuthError",
    "Claims",
    "JwksKeys",
    "MarketData",
    "McpService",
    "ProtectedResource",
    "Quote",
    "RowSecurityOffError",
    "ServerDeps",
    "SigningKeys",
    "StaticKey",
    "TenantBook",
    "TenantBookSource",
    "TenantRepository",
    "TokenVerifier",
    "ToolDeps",
    "ToolOutput",
    "ToolSpec",
    "UnknownSymbolError",
    "UnknownTenantError",
    "build_app",
    "build_server",
    "create_mcp_app",
    "current_tenant",
    "money_text",
]
