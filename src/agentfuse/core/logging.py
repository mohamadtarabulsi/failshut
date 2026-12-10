"""structlog configuration for a process that runs agentfuse.

The library configures nothing on import; the host calls :func:`configure_logging` once.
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
        silent: Emit nothing.
        stream: Where lines go; standard output when omitted. Ignored with ``stdlib``.
        stdlib: Send events to the standard ``logging`` module under the emitting module's name.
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
        # No stream: follow sys.stdout even if it is replaced later.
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
