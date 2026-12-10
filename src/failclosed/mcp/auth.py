"""Bearer-token verification done by the MCP server itself.

The server does not pass tokens through to anything else and does not trust a proxy to
have checked them. Every request carries an RS256 JWT, verified here against the
issuer's public key:

* the algorithm is pinned to RS256 (``none`` and HMAC tokens are refused);
* ``exp``, ``iat``, ``iss``, ``aud``, ``sub`` and ``jti`` are required;
* the lifetime (``exp - iat``) is capped;
* ``sub`` must look like a tenant id; it becomes the tenant for every tool call;
* ``scope`` lists entitlements; unknown scopes are dropped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import jwt

KNOWN_SCOPES: frozenset[str] = frozenset({"quotes:read", "positions:read", "risk:check"})
_TENANT_RE = re.compile(r"^[A-Z][A-Z0-9-]{2,63}$")
_ALGORITHMS = ["RS256"]


class AuthError(Exception):
    """The token is missing, malformed, expired or not ours."""


@dataclass(frozen=True)
class Claims:
    """What a verified token grants."""

    tenant: str
    scopes: frozenset[str]
    token_id: str


class TokenVerifier:
    """Verifies RS256 bearer tokens for one issuer and audience."""

    def __init__(
        self,
        public_key_pem: bytes,
        *,
        issuer: str,
        audience: str,
        max_lifetime_s: int,
        leeway_s: int = 5,
    ) -> None:
        """Create the verifier.

        Args:
            public_key_pem: The issuer's RSA public key.
            issuer: Expected ``iss``.
            audience: Expected ``aud``.
            max_lifetime_s: Longest ``exp - iat`` accepted.
            leeway_s: Clock skew allowed on time claims.
        """
        self._key = public_key_pem
        self._issuer = issuer
        self._audience = audience
        self._max_lifetime = max_lifetime_s
        self._leeway = leeway_s

    def verify(self, token: str) -> Claims:
        """Verify a token and extract its claims.

        Args:
            token: The raw JWT.

        Returns:
            The verified claims.

        Raises:
            AuthError: For any defect.
        """
        try:
            payload = jwt.decode(
                token,
                self._key,
                algorithms=_ALGORITHMS,
                audience=self._audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "iss", "aud", "sub", "jti"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthError(f"invalid token: {type(exc).__name__}") from exc
        lifetime = int(payload["exp"]) - int(payload["iat"])
        if lifetime > self._max_lifetime:
            raise AuthError(f"token lifetime {lifetime}s exceeds {self._max_lifetime}s")
        tenant = payload["sub"]
        if not isinstance(tenant, str) or not _TENANT_RE.match(tenant):
            raise AuthError("sub is not a tenant id")
        raw_scope = payload.get("scope", "")
        scopes = frozenset(raw_scope.split()) & KNOWN_SCOPES if isinstance(raw_scope, str) else frozenset()
        return Claims(tenant=tenant, scopes=scopes, token_id=str(payload["jti"]))


def bearer_token(authorization: str | None) -> str:
    """Extract the token from an ``Authorization`` header value.

    Args:
        authorization: The header value.

    Returns:
        The token.

    Raises:
        AuthError: Missing header or not a bearer token.
    """
    if not authorization:
        raise AuthError("missing bearer token")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip() or " " in token.strip():
        raise AuthError("Authorization must be 'Bearer <token>'")
    return token.strip()
