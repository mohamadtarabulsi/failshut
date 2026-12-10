"""Operator commands. Each one reads settings from ``FAILCLOSED_*`` environment variables."""

from __future__ import annotations

import sys
from typing import TextIO, cast

from pydantic import ValidationError

from failclosed.core.logging import configure_logging
from failclosed.core.settings import ENV_PREFIX, MissingSettingError, Settings, UnknownSettingError


class _StandardError:
    """A stream that writes to whatever ``sys.stderr`` is at the time of each write."""

    def write(self, text: str) -> int:
        """Write to the current standard error.

        Args:
            text: The text.

        Returns:
            The number of characters written.
        """
        return sys.stderr.write(text)

    def flush(self) -> None:
        """Flush the current standard error."""
        sys.stderr.flush()


def configure_cli_logging() -> None:
    """Send log lines to standard error in a readable format.

    Standard output then holds only what the command reports (the JSON of ``status``, for
    example), so it stays parseable when something is wrong and log lines are emitted.
    """
    configure_logging(json=False, stream=cast(TextIO, _StandardError()))


def load_settings(*required: str) -> Settings | None:
    """Read the ``FAILCLOSED_*`` settings, or explain on stderr why they are unusable.

    An unknown, unparseable or out-of-range variable is a configuration error, reported
    in one line that names the variable (with exit code 2 by the caller) rather than as a
    traceback. Unknown names are refused even for a command in the safe direction, such
    as engaging the kill switch: an unknown name is usually a misspelt database or Redis
    URL, and a command that went ahead would write to another store and report success.
    For the same reason a store the command uses must be named: there is no default.

    Args:
        *required: Settings that must be set and non-empty, such as ``"database_url"``.

    Returns:
        The settings, or ``None`` after printing the problem.
    """
    try:
        settings = Settings.from_env()
        settings.require(*required)
    except (UnknownSettingError, MissingSettingError) as exc:
        reason = f"{exc} (misspelt? fix or unset them)" if isinstance(exc, UnknownSettingError) else str(exc)
    except ValidationError as exc:
        reason = "; ".join(
            f"{ENV_PREFIX}{'_'.join(str(part) for part in error['loc']).upper()}: {error['msg']}"
            for error in exc.errors()
        )
    except ValueError as exc:  # MoneyError, which already names the variable
        reason = str(exc)
    else:
        return settings
    print(f"settings refused: {reason}", file=sys.stderr)
    return None
