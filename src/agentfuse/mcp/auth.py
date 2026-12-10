"""Bearer-token verification done by the MCP server itself.

The server does not pass tokens through to anything else and does not trust a proxy to
have checked them. Every request carries a signed JWT access token, verified here:

* the signing key is a fixed public key (:class:`StaticKey`) or comes from an identity
  provider's JWKS endpoint (:class:`JwksKeys`), chosen by the token's ``kid``;
* only asymmetric algorithms are accepted (RS256 by default): ``none`` and HMAC tokens
  are refused, so a public key can never be used as a shared secret;
* ``exp``, ``iat``, ``iss`` and ``aud`` are required and the issuer and audience are
  pinned: a token minted for another service is refused;
* the lifetime (``exp - iat``) is capped;
* one claim (``sub`` by default) names the tenant and must match a closed pattern; it
  becomes the tenant for every tool call;
* scopes come from ``scope`` (space separated) or ``scp`` (a list), bounded in number
  and length. The server checks each tool's scope against them.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import jwt
import structlog

DEFAULT_TENANT_PATTERN = re.compile(r"[A-Z][A-Z0-9-]{2,63}")
"""Tenant ids such as ``ACCT-DEMO-0001``, matched in full. Pass another pattern for UUIDs or IdP subjects."""
MAX_TOKEN_ID = 128

ASYMMETRIC_ALGORITHMS: frozenset[str] = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)
_MAX_SCOPES = 64
_MAX_SCOPE_LEN = 128

logger = structlog.get_logger(__name__)


class AuthError(Exception):
    """The token is missing, malformed, expired or not ours."""


@dataclass(frozen=True)
class Claims:
    """What a verified token grants."""

    tenant: str
    scopes: frozenset[str]
    token_id: str


class SigningKeys(Protocol):
    """Finds the public key that should have signed a token."""

    async def key_for(self, token: str) -> Any:  # noqa: ANN401 - PyJWT accepts several key types
        """Return the verification key for ``token``.

        Raises:
            AuthError: No usable key.
        """
        ...


class StaticKey:
    """One fixed public key, in PEM."""

    def __init__(self, public_key_pem: bytes) -> None:
        """Hold the key.

        Args:
            public_key_pem: The issuer's public key.
        """
        self._pem = public_key_pem

    async def key_for(self, token: str) -> bytes:
        """Return the fixed key.

        Args:
            token: The raw JWT (unused).

        Returns:
            The PEM key.
        """
        return self._pem


class JwksKeys:
    """Public keys published by an identity provider at a JWKS URL.

    Keys are cached and picked by the token's ``kid``. An unknown ``kid`` triggers a
    refetch (rate-limited by PyJWT), so key rotation at the provider needs no restart.
    If the endpoint cannot be reached, verification fails: no key, no access. After a
    failed fetch, requests are refused without fetching for ``retry_after_s``, so an
    outage fails fast instead of queueing one blocked fetch per request.
    """

    def __init__(
        self,
        url: str,
        *,
        timeout_s: float,
        cache_ttl_s: int = 300,
        retry_after_s: float = 5.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the key source.

        Args:
            url: The provider's ``jwks_uri``.
            timeout_s: Timeout for one fetch.
            cache_ttl_s: How long fetched keys are trusted before a refetch.
            retry_after_s: How long to refuse without fetching after a failed fetch.
            monotonic: Clock for the back-off (injectable for tests).
        """
        self._timeout = timeout_s
        self._retry_after_s = retry_after_s
        self._monotonic = monotonic
        self._unavailable_until = float("-inf")
        self._lock = asyncio.Lock()
        # The fetch timeout is passed as given: truncating 0.5 to 0 would refuse every token.
        self._client = jwt.PyJWKClient(url, cache_keys=True, lifespan=cache_ttl_s, timeout=timeout_s)

    async def key_for(self, token: str) -> Any:  # noqa: ANN401 - PyJWT key object
        """Fetch (or reuse) the key named by the token's ``kid``.

        Args:
            token: The raw JWT.

        Returns:
            The verification key.

        Raises:
            AuthError: The JWKS cannot be fetched or has no matching key.
        """
        if self._monotonic() < self._unavailable_until:
            raise AuthError("no signing key: key set unavailable")
        try:
            async with asyncio.timeout(self._timeout + 1), self._lock:
                signing_key = await asyncio.to_thread(self._client.get_signing_key_from_jwt, token)
        except (jwt.PyJWKClientConnectionError, OSError, TimeoutError) as exc:
            self._unavailable_until = self._monotonic() + self._retry_after_s
            raise AuthError(f"no signing key: {type(exc).__name__}") from exc
        except jwt.PyJWTError as exc:
            raise AuthError(f"no signing key: {type(exc).__name__}") from exc
        return signing_key.key


class TokenVerifier:
    """Verifies signed bearer tokens for one issuer and audience."""

    def __init__(
        self,
        keys: SigningKeys | bytes,
        *,
        issuer: str,
        audience: str,
        max_lifetime_s: int,
        leeway_s: int = 5,
        algorithms: Iterable[str] = ("RS256",),
        tenant_claim: str = "sub",
        tenant_pattern: re.Pattern[str] = DEFAULT_TENANT_PATTERN,
    ) -> None:
        """Create the verifier.

        Args:
            keys: Where the public key comes from; raw PEM bytes mean a :class:`StaticKey`.
            issuer: Expected ``iss``.
            audience: Expected ``aud`` (this server's identifier at the provider).
            max_lifetime_s: Longest ``exp - iat`` accepted.
            leeway_s: Clock skew allowed on time claims.
            algorithms: Accepted signature algorithms; asymmetric ones only.
            tenant_claim: The claim that names the tenant.
            tenant_pattern: A tenant id must match this pattern in full.

        Raises:
            ValueError: An algorithm is symmetric, unknown or ``none``.
        """
        self._keys = StaticKey(keys) if isinstance(keys, bytes) else keys
        self._algorithms = list(algorithms)
        unsafe = set(self._algorithms) - ASYMMETRIC_ALGORITHMS
        if unsafe or not self._algorithms:
            raise ValueError(f"only asymmetric algorithms are accepted, got {sorted(unsafe) or 'none'}")
        self._issuer = issuer
        self._audience = audience
        self._max_lifetime = max_lifetime_s
        self._leeway = leeway_s
        self._tenant_claim = tenant_claim
        self._tenant_pattern = tenant_pattern

    async def verify(self, token: str) -> Claims:
        """Verify a token and extract its claims.

        Args:
            token: The raw JWT.

        Returns:
            The verified claims.

        Raises:
            AuthError: For any defect.
        """
        key = await self._keys.key_for(token)
        try:
            payload = jwt.decode(
                token,
                key,
                algorithms=self._algorithms,
                audience=self._audience,
                issuer=self._issuer,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "iss", "aud", self._tenant_claim]},
            )
        except jwt.PyJWTError as exc:
            # The class names the check that failed; it goes to the log, not the caller.
            logger.info("mcp.token_rejected", error=type(exc).__name__)
            raise AuthError("invalid token") from exc
        lifetime = int(payload["exp"]) - int(payload["iat"])
        if lifetime > self._max_lifetime:
            raise AuthError(f"token lifetime {lifetime}s exceeds {self._max_lifetime}s")
        tenant = payload[self._tenant_claim]
        if not isinstance(tenant, str) or not self._tenant_pattern.fullmatch(tenant):
            raise AuthError(f"{self._tenant_claim} is not a tenant id")
        jti = payload.get("jti")
        if isinstance(jti, str) and 0 < len(jti) <= MAX_TOKEN_ID:
            token_id = jti
        else:  # no usable jti: a stable digest of the token still ties the audit row to it
            token_id = hashlib.sha256(token.encode()).hexdigest()[:32]
        return Claims(tenant=tenant, scopes=scopes_of(payload), token_id=token_id[:128])


def scopes_of(payload: Mapping[str, Any]) -> frozenset[str]:
    """Collect scopes from ``scope`` (space separated) and ``scp`` (a list or a string).

    Malformed entries are dropped, and at most 64 scopes of up to 128 characters count.

    Args:
        payload: Verified token claims.

    Returns:
        The scopes.
    """
    found: list[str] = []
    for claim in ("scope", "scp"):
        value = payload.get(claim)
        if isinstance(value, str):
            found.extend(value.split())
        elif isinstance(value, list):
            found.extend(item for item in value if isinstance(item, str))
    return frozenset(s for s in found[:_MAX_SCOPES] if 0 < len(s) <= _MAX_SCOPE_LEN and " " not in s)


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
