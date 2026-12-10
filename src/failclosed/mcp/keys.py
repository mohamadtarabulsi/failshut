"""Runtime RSA keys and token issuing for the demo and tests.

Keys are generated in memory at start-up and never written to the repository. A real
deployment verifies tokens from its own identity provider and only needs the public key.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


@dataclass(frozen=True)
class KeyPair:
    """An RSA key pair in PEM form."""

    private_pem: bytes
    public_pem: bytes


def generate_keypair() -> KeyPair:
    """Generate a fresh 2048-bit RSA key pair.

    Returns:
        The pair, PEM-encoded.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return KeyPair(private_pem=private_pem, public_pem=public_pem)


def issue_token(
    keys: KeyPair,
    *,
    tenant: str,
    scopes: Iterable[str],
    issuer: str,
    audience: str,
    now: datetime,
    lifetime: timedelta = timedelta(minutes=15),
) -> str:
    """Sign an RS256 token.

    Args:
        keys: Signing keys.
        tenant: The ``sub`` claim.
        scopes: Entitlements.
        issuer: ``iss``.
        audience: ``aud``.
        now: Issue time.
        lifetime: Validity.

    Returns:
        The encoded JWT.
    """
    claims = {
        "sub": tenant,
        "scope": " ".join(sorted(scopes)),
        "iss": issuer,
        "aud": audience,
        "iat": int(now.timestamp()),
        "exp": int((now + lifetime).timestamp()),
        "jti": uuid.uuid4().hex,
    }
    return jwt.encode(claims, keys.private_pem, algorithm="RS256")
