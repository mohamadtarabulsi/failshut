"""Operator commands. Each one reads settings from ``FAILCLOSED_*`` environment variables."""

from __future__ import annotations

import sys

from failclosed.core.settings import Settings


def load_settings() -> Settings | None:
    """Read the ``FAILCLOSED_*`` settings, or explain on stderr why they are unusable.

    An unknown, unparseable or out-of-range variable is a configuration error, reported
    in one line (with exit code 2 by the caller) rather than as a traceback.

    Returns:
        The settings, or ``None`` after printing the problem.
    """
    try:
        return Settings.from_env()
    except ValueError as exc:  # pydantic's ValidationError, MoneyError and UnknownSettingError
        print(f"settings refused: {exc}", file=sys.stderr)
        return None
