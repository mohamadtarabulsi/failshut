"""Crash-safe file writes: temp file in the same directory, fsync, atomic rename, fsync dir.

A reader sees either the old content or the new content, never a torn file. If the
write fails, the original is untouched and the temp file is removed.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path


def _fsync_dir(directory: Path) -> None:
    # Directory fsync makes the rename durable. Some filesystems refuse to open a
    # directory for this; the rename itself is still atomic there.
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write_bytes(target: str | os.PathLike[str], data: bytes, *, mode: int = 0o644) -> Path:
    """Write ``data`` to ``target`` atomically.

    Args:
        target: Destination path. Its directory must exist.
        data: Bytes to write.
        mode: Permission bits for the new file.

    Returns:
        The destination path.
    """
    path = Path(target)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.chmod(mode)
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
    _fsync_dir(path.parent)
    return path


def atomic_write_text(
    target: str | os.PathLike[str], text: str, *, encoding: str = "utf-8", mode: int = 0o644
) -> Path:
    """Write ``text`` to ``target`` atomically.

    Args:
        target: Destination path.
        text: Text to write.
        encoding: Text encoding.
        mode: Permission bits for the new file.

    Returns:
        The destination path.
    """
    return atomic_write_bytes(target, text.encode(encoding), mode=mode)
