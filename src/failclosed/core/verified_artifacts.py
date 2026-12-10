"""Load an artifact only after proving its recorded digest, and catch swaps after the check.

Deserializing a model, cache or checkpoint can execute code, so loading by path alone
trusts whatever last wrote to that path. Every rule below is a refusal:

* digest recorded and matching        -> load;
* digest recorded and mismatched      -> :class:`ArtifactDigestMismatchError`;
* no digest recorded at all           -> :class:`ArtifactUnrecordedError`;
* bytes changed after verification    -> :class:`ArtifactSwappedError`;
* remote revision not a pinned commit -> :class:`RevisionUnpinnedError`.

:func:`load_verified` hashes and loads through ONE open file descriptor, so the bytes
that were hashed are the bytes the loader reads even if the path is replaced mid-load.
:class:`VerifiedFile` covers the split case (check now, read later): it re-hashes at read
time and refuses if the content no longer matches what was checked.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_CHUNK = 1 << 20
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")


class VerifiedArtifactError(Exception):
    """Base class for artifact verification refusals."""


class ArtifactUnrecordedError(VerifiedArtifactError):
    """No digest was recorded for the artifact, so it cannot be verified."""


class ArtifactDigestMismatchError(VerifiedArtifactError):
    """The artifact's bytes do not hash to the recorded digest."""


class ArtifactSwappedError(VerifiedArtifactError):
    """The artifact changed between verification and use."""


class RevisionUnpinnedError(VerifiedArtifactError):
    """A remote revision is a branch or tag, not a full commit sha."""


def _sha256_stream(handle: BinaryIO) -> str:
    hasher = hashlib.sha256()
    for chunk in iter(lambda: handle.read(_CHUNK), b""):
        hasher.update(chunk)
    return hasher.hexdigest()


def sha256_of_file(path: str | Path) -> str:
    """Return the hex sha256 of a file, streamed in chunks.

    Args:
        path: File to hash.

    Returns:
        Lower-case hex digest.
    """
    with Path(path).open("rb") as handle:
        return _sha256_stream(handle)


def _require_recorded(path: Path, expected_sha256: str | None) -> str:
    if not expected_sha256:
        raise ArtifactUnrecordedError(f"refusing {path}: no sha256 was recorded for it")
    digest = expected_sha256.strip().lower()
    if not _SHA256_HEX.match(digest):
        raise ArtifactUnrecordedError(f"refusing {path}: recorded digest is not a sha256 hex string")
    return digest


def load_verified[T](path: str | Path, *, expected_sha256: str | None, loader: Callable[[BinaryIO], T]) -> T:
    """Hash ``path`` and, if it matches, deserialize it from the same open descriptor.

    Args:
        path: Artifact to load.
        expected_sha256: Digest recorded when the artifact was written.
        loader: Reads the artifact from a binary handle positioned at zero.

    Returns:
        Whatever ``loader`` returns.

    Raises:
        ArtifactUnrecordedError: No (valid) digest was recorded.
        ArtifactDigestMismatchError: The bytes hash to something else.
    """
    resolved = Path(path)
    expected = _require_recorded(resolved, expected_sha256)
    with resolved.open("rb") as handle:
        actual = _sha256_stream(handle)
        if not hmac.compare_digest(actual, expected):
            raise ArtifactDigestMismatchError(
                f"refusing {resolved}: recorded sha256 {expected[:12]} but bytes hash to {actual[:12]}"
            )
        handle.seek(0)
        return loader(handle)


@dataclass(frozen=True)
class VerifiedFile:
    """A file whose digest was proven at check time, re-proven at read time."""

    path: Path
    sha256: str

    @classmethod
    def check(cls, path: str | Path, *, expected_sha256: str | None) -> VerifiedFile:
        """Verify ``path`` now.

        Args:
            path: The file.
            expected_sha256: The recorded digest.

        Returns:
            A handle that remembers the verified digest.

        Raises:
            ArtifactUnrecordedError: No (valid) digest was recorded.
            ArtifactDigestMismatchError: The bytes hash to something else.
        """
        resolved = Path(path)
        expected = _require_recorded(resolved, expected_sha256)
        actual = sha256_of_file(resolved)
        if not hmac.compare_digest(actual, expected):
            raise ArtifactDigestMismatchError(
                f"refusing {resolved}: recorded sha256 {expected[:12]} but bytes hash to {actual[:12]}"
            )
        return cls(path=resolved, sha256=actual)

    def read_bytes(self) -> bytes:
        """Read the file, refusing if it is no longer the verified content.

        Returns:
            The verified bytes.

        Raises:
            ArtifactSwappedError: The file changed after :meth:`check`.
        """
        data = self.path.read_bytes()
        if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), self.sha256):
            raise ArtifactSwappedError(f"refusing {self.path}: content changed after it was verified")
        return data


def require_pinned_revision(revision: str | None) -> str:
    """Refuse a remote revision unless it is a full 40-hex commit sha.

    Branches and tags move; a commit sha does not.

    Args:
        revision: The revision a caller wants to fetch.

    Returns:
        The revision, unchanged.

    Raises:
        RevisionUnpinnedError: The revision is missing, a branch, a tag or an abbreviated sha.
    """
    if revision is None or not _COMMIT_SHA.match(revision):
        raise RevisionUnpinnedError(f"refusing revision {revision!r}: pin a full 40-hex commit sha")
    return revision


def digest_sidecar(artifact: str | Path) -> Path:
    """Return the sidecar path that records ``artifact``'s sha256 (``<name>.sha256``).

    Args:
        artifact: The artifact path.

    Returns:
        The sidecar path.
    """
    resolved = Path(artifact)
    return resolved.with_suffix(resolved.suffix + ".sha256")


def recorded_sha256(artifact: str | Path) -> str | None:
    """Read the digest recorded beside ``artifact``.

    Args:
        artifact: The artifact path.

    Returns:
        The recorded digest, or ``None`` when nothing was recorded.
    """
    sidecar = digest_sidecar(artifact)
    if not sidecar.exists():
        return None
    return sidecar.read_text(encoding="utf-8").strip() or None
