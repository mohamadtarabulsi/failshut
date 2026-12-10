"""Operator commands. Each one reads settings from ``AGENTFUSE_*`` environment variables."""

from __future__ import annotations

import sys
from typing import TextIO, cast

from pydantic import ValidationError

from agentfuse.core.logging import configure_logging
from agentfuse.core.settings import ENV_PREFIX, MissingSettingError, Settings, UnknownSettingError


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

    Standard output then holds only the command's own report.
    """
    configure_logging(json=False, stream=cast(TextIO, _StandardError()))


def load_settings(*required: str) -> Settings | None:
    """Read the ``AGENTFUSE_*`` settings, or explain on stderr why they are unusable.

    Unknown names are refused even for safe commands: they are usually a misspelt store URL.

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
