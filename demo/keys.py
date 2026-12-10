"""Demo token issuer: make a keypair at runtime and mint short-lived tokens.

``python -m demo.keys init DIR`` writes ``issuer.pem`` (private, mode 0600) and
``issuer.pub.pem`` into ``DIR``; ``python -m demo.keys token DIR ACCT-DEMO-0001`` prints
a token. Nothing here is committed: ``*.pem`` is git-ignored and keys are generated
fresh wherever this runs.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from failclosed.core.settings import Settings
from failclosed.mcp.keys import KeyPair, generate_keypair, issue_token
from failclosed.mcp.tools import BUILTIN_SCOPES

PRIVATE_NAME = "issuer.pem"
PUBLIC_NAME = "issuer.pub.pem"


def init_keys(directory: Path) -> Path:
    """Generate a keypair into ``directory`` unless one is already there.

    Args:
        directory: Target directory (created if missing).

    Returns:
        Path of the public key.
    """
    directory.mkdir(parents=True, exist_ok=True)
    private, public = directory / PRIVATE_NAME, directory / PUBLIC_NAME
    if not private.exists():
        keys = generate_keypair()
        fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(keys.private_pem)
        public.write_bytes(keys.public_pem)
    return public


def load_keys(directory: Path) -> KeyPair:
    """Read a keypair written by :func:`init_keys`.

    Args:
        directory: Key directory.

    Returns:
        The keypair.
    """
    return KeyPair(
        private_pem=(directory / PRIVATE_NAME).read_bytes(), public_pem=(directory / PUBLIC_NAME).read_bytes()
    )


def main(argv: list[str] | None = None) -> int:
    """Run ``init`` or ``token``.

    Args:
        argv: Command-line arguments.

    Returns:
        Exit code.
    """
    parser = argparse.ArgumentParser(prog="python -m demo.keys", description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    init = sub.add_parser("init")
    init.add_argument("dir", type=Path)
    token = sub.add_parser("token")
    token.add_argument("dir", type=Path)
    token.add_argument("tenant")
    token.add_argument("--scope", action="append", choices=sorted(BUILTIN_SCOPES))
    args = parser.parse_args(argv)
    if args.action == "init":
        print(init_keys(args.dir))
        return 0
    settings = Settings.from_env()
    sys.stdout.write(
        issue_token(
            load_keys(args.dir),
            tenant=args.tenant,
            scopes=args.scope or sorted(BUILTIN_SCOPES),
            issuer=settings.mcp_issuer,
            audience=settings.mcp_audience,
            now=datetime.now(UTC),
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
