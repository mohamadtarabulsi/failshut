"""A locked-down MCP server: the server verifies every token itself and trusts no argument.

Start with :func:`create_mcp_app` (from settings) or :func:`build_app` (from parts). Add
your own tools as :class:`ToolSpec` entries, each with its own scope.
"""

from __future__ import annotations

from failclosed.mcp.app import (
    McpService,
    create_mcp_app,
)
from failclosed.mcp.auth import (
    AuthError,
    Claims,
    JwksKeys,
    SigningKeys,
    StaticKey,
    TokenVerifier,
)
from failclosed.mcp.guard import (
    ProtectedResource,
)
from failclosed.mcp.market import (
    MarketData,
    Quote,
    UnknownSymbolError,
)
from failclosed.mcp.repository import (
    RowSecurityOffError,
    TenantBook,
    TenantRepository,
    UnknownTenantError,
)
from failclosed.mcp.server import (
    DEFAULT_INSTRUCTIONS,
    ServerDeps,
    build_app,
    build_server,
)
from failclosed.mcp.tenancy import (
    current_tenant,
)
from failclosed.mcp.tools import (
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
