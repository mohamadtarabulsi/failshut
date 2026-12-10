"""structlog configuration for a process that runs failclosed.

The library only emits: every module logs through ``structlog.get_logger(__name__)`` and
configures nothing on import. The host process decides where lines go, by calling
:func:`configure_logging` once at startup (the demo services and the CLIs do) or by
configuring structlog itself. Unconfigured, structlog's own default applies (readable
lines on stdout).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TextIO

import structlog


def configure_logging(
    *,
    json: bool = True,
    level: int = logging.INFO,
    silent: bool = False,
    stream: TextIO | None = None,
    stdlib: bool = False,
) -> None:
    """Configure structlog for JSON (machines) or console (humans) output.

    Args:
        json: Render JSON lines when ``True``; a readable console format otherwise.
        level: Minimum level to emit.
        silent: Emit nothing (for output meant for people, such as the demo).
        stream: Where lines go; standard output when omitted. Ignored with ``stdlib``.
        stdlib: Hand each rendered event to the standard ``logging`` module, under the
            emitting module's name (``failclosed.llm.gateway`` and so on), so the host's
            handlers, levels and formatters apply.
    """
    renderer: structlog.typing.Processor = (
        structlog.processors.JSONRenderer() if json else structlog.dev.ConsoleRenderer(colors=False)
    )
    factory: Callable[..., Any]
    if silent:
        factory = structlog.ReturnLoggerFactory()
    elif stdlib:
        factory = structlog.stdlib.LoggerFactory()
    else:
        # Without a stream, each logger resolves sys.stdout when it is made, so a
        # replaced stdout (a test capture, a daemon redirect) is followed.
        factory = structlog.PrintLoggerFactory(file=stream)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=factory,
        cache_logger_on_first_use=False,
    )
