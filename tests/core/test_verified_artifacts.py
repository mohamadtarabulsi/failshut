"""Artifacts load only after their recorded digest is proven, and swaps are caught."""

import hashlib
import io
from pathlib import Path

import pytest

from failclosed.core.verified_artifacts import (
    ArtifactDigestMismatchError,
    ArtifactSwappedError,
    ArtifactUnrecordedError,
    RevisionUnpinnedError,
    VerifiedFile,
    digest_sidecar,
    load_verified,
    recorded_sha256,
    require_pinned_revision,
)


def _write(tmp_path: Path, data: bytes) -> tuple[Path, str]:
    path = tmp_path / "model.bin"
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


def test_matching_digest_loads_through_the_same_handle(tmp_path: Path) -> None:
    path, digest = _write(tmp_path, b"weights-v1")
    assert load_verified(path, expected_sha256=digest, loader=io.BufferedReader.read) == b"weights-v1"


def test_digest_mismatch_refuses_before_the_loader_runs(tmp_path: Path) -> None:
    path, _ = _write(tmp_path, b"weights-v1")
    calls: list[str] = []

    def loader(handle: io.BufferedReader) -> bytes:
        calls.append("loaded")
        return handle.read()

    with pytest.raises(ArtifactDigestMismatchError):
        load_verified(path, expected_sha256=hashlib.sha256(b"other").hexdigest(), loader=loader)
    assert calls == []


@pytest.mark.parametrize("recorded", [None, "", "not-a-digest", "ab" * 31])
def test_unrecorded_or_malformed_digest_refuses(tmp_path: Path, recorded: str | None) -> None:
    path, _ = _write(tmp_path, b"weights-v1")
    with pytest.raises(ArtifactUnrecordedError):
        load_verified(path, expected_sha256=recorded, loader=io.BufferedReader.read)
    with pytest.raises(ArtifactUnrecordedError):
        VerifiedFile.check(path, expected_sha256=recorded)


def test_swap_after_check_is_refused_at_read_time(tmp_path: Path) -> None:
    path, digest = _write(tmp_path, b"weights-v1")
    verified = VerifiedFile.check(path, expected_sha256=digest)
    assert verified.read_bytes() == b"weights-v1"
    path.write_bytes(b"weights-evil")
    with pytest.raises(ArtifactSwappedError):
        verified.read_bytes()


@pytest.mark.parametrize("revision", [None, "main", "v1.2.0", "a" * 39, "A" * 40, "g" * 40])
def test_unpinned_revision_refuses(revision: str | None) -> None:
    with pytest.raises(RevisionUnpinnedError):
        require_pinned_revision(revision)
    assert require_pinned_revision("0123456789abcdef0123456789abcdef01234567")


def test_sidecar_records_the_digest(tmp_path: Path) -> None:
    path, digest = _write(tmp_path, b"weights-v1")
    assert recorded_sha256(path) is None
    digest_sidecar(path).write_text(digest + "\n", encoding="utf-8")
    assert digest_sidecar(path).name == "model.bin.sha256"
    assert recorded_sha256(path) == digest
