"""structlog configuration: one JSON object per line on stdout."""

from __future__ import annotations

import logging

import structlog


def configure_logging(*, json: bool = True, level: int = logging.INFO, silent: bool = False) -> None:
    """Configure structlog for JSON (machines) or console (humans) output.

    Args:
        json: Render JSON lines when ``True``; a readable console format otherwise.
        level: Minimum level to emit.
        silent: Emit nothing (for output meant for people, such as the demo).
    """
    renderer: structlog.typing.Processor = (
        structlog.processors.JSONRenderer() if json else structlog.dev.ConsoleRenderer(colors=False)
    )
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        # No file bound here: each logger resolves sys.stdout when it is made, so a
        # replaced stdout (a test capture, a daemon redirect) is followed.
        logger_factory=structlog.ReturnLoggerFactory() if silent else structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
