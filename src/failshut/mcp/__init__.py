"""A locked-down MCP server: the server verifies every token itself and trusts no argument.

Start with :func:`create_mcp_app` (from settings) or :func:`build_app` (from parts).
"""

from __future__ import annotations

from failshut.mcp.app import (
    McpService,
    create_mcp_app,
)
from failshut.mcp.auth import (
    AuthError,
    Claims,
    JwksKeys,
    SigningKeys,
    StaticKey,
    TokenVerifier,
)
from failshut.mcp.guard import (
    ProtectedResource,
)
from failshut.mcp.market import (
    MarketData,
    Quote,
    UnknownSymbolError,
)
from failshut.mcp.repository import (
    RowSecurityOffError,
    TenantBook,
    TenantRepository,
    UnknownTenantError,
)
from failshut.mcp.server import (
    DEFAULT_INSTRUCTIONS,
    ServerDeps,
    build_app,
    build_server,
)
from failshut.mcp.tenancy import (
    current_tenant,
)
from failshut.mcp.tools import (
    BUILTIN_SCOPES,
    TOOLS,
    TenantBookSource,
    ToolDeps,
    ToolOutput,
    ToolRefusalError,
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
    "ToolRefusalError",
    "ToolSpec",
    "UnknownSymbolError",
    "UnknownTenantError",
    "build_app",
    "build_server",
    "create_mcp_app",
    "current_tenant",
    "money_text",
]
