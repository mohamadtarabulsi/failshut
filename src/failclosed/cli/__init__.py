"""Operator commands. Each one reads settings from ``FAILCLOSED_*`` environment variables."""

from __future__ import annotations

import sys

from pydantic import ValidationError

from failclosed.core.settings import ENV_PREFIX, Settings, UnknownSettingError


def load_settings() -> Settings | None:
    """Read the ``FAILCLOSED_*`` settings, or explain on stderr why they are unusable.

    An unknown, unparseable or out-of-range variable is a configuration error, reported
    in one line that names the variable (with exit code 2 by the caller) rather than as a
    traceback. Unknown names are refused even for a command in the safe direction, such
    as engaging the kill switch: an unknown name is usually a misspelt database or Redis
    URL, and a command that went ahead would write to the default store and report
    success.

    Returns:
        The settings, or ``None`` after printing the problem.
    """
    try:
        return Settings.from_env()
    except UnknownSettingError as exc:
        reason = f"{exc} (misspelt? fix or unset them)"
    except ValidationError as exc:
        reason = "; ".join(
            f"{ENV_PREFIX}{'_'.join(str(part) for part in error['loc']).upper()}: {error['msg']}"
            for error in exc.errors()
        )
    except ValueError as exc:  # MoneyError, which already names the variable
        reason = str(exc)
    print(f"settings refused: {reason}", file=sys.stderr)
    return None
