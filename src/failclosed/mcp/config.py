"""Build the MCP server's authentication pieces from :class:`~failclosed.core.settings.Settings`.

A deployment sets ``FAILCLOSED_MCP_*`` variables instead of writing glue code: either a
public key file or a JWKS URL, the issuer and audience, the tenant claim and pattern, and,
for OAuth discovery by MCP clients, the resource URL and authorization servers.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from pathlib import Path

from failclosed.core.settings import Settings
from failclosed.mcp.auth import JwksKeys, SigningKeys, StaticKey, TokenVerifier
from failclosed.mcp.guard import ProtectedResource


def split_list(text: str) -> list[str]:
    """Split a comma-separated setting, dropping blanks.

    Args:
        text: The setting.

    Returns:
        The items.
    """
    return [item.strip() for item in text.split(",") if item.strip()]


async def signing_keys_from_settings(settings: Settings) -> SigningKeys:
    """Choose the key source: the JWKS URL or the public key file (exactly one).

    Args:
        settings: Process settings.

    Returns:
        The key source.

    Raises:
        ValueError: Neither or both are configured.
        OSError: The key file cannot be read.
    """
    if bool(settings.mcp_jwks_url) == bool(settings.mcp_public_key_file):
        raise ValueError("set exactly one of FAILCLOSED_MCP_JWKS_URL and FAILCLOSED_MCP_PUBLIC_KEY_FILE")
    if settings.mcp_jwks_url:
        return JwksKeys(settings.mcp_jwks_url, timeout_s=settings.mcp_jwks_timeout_s)
    pem = await asyncio.to_thread(Path(settings.mcp_public_key_file).read_bytes)
    return StaticKey(pem)


async def verifier_from_settings(settings: Settings) -> TokenVerifier:
    """Build the token verifier the settings describe.

    Args:
        settings: Process settings.

    Returns:
        The verifier.
    """
    return TokenVerifier(
        await signing_keys_from_settings(settings),
        issuer=settings.mcp_issuer,
        audience=settings.mcp_audience,
        max_lifetime_s=settings.mcp_token_max_lifetime_s,
        algorithms=split_list(settings.mcp_algorithms),
        tenant_claim=settings.mcp_tenant_claim,
        tenant_pattern=re.compile(settings.mcp_tenant_pattern),
    )


def resource_from_settings(settings: Settings, scopes: Iterable[str]) -> ProtectedResource | None:
    """Build the protected-resource metadata, or ``None`` when no resource URL is set.

    Args:
        settings: Process settings.
        scopes: Scopes the served tools use.

    Returns:
        The metadata, or ``None``.
    """
    if not settings.mcp_resource_url:
        return None
    return ProtectedResource(
        resource=settings.mcp_resource_url,
        authorization_servers=tuple(split_list(settings.mcp_authorization_servers)),
        scopes_supported=tuple(sorted(set(scopes))),
    )
