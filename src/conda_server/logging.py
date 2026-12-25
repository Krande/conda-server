from __future__ import annotations

import logging
import sys
from typing import TextIO

import structlog

from conda_server.config import LoggingSettings

_HANDLER_NAME = "conda_server"


def configure_logging(settings: LoggingSettings, *, stream: TextIO | None = None) -> None:
    """Send structlog's and the standard library's records through one handler.

    ``stream`` is stdout unless given. A command that prints a result passes
    stderr, so that its log lines stay out of it. Calling this again replaces
    the handler.
    """
    level = getattr(logging, settings.level.upper(), logging.INFO)
    if stream is None:
        stream = sys.stdout

    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    if settings.format == "json":
        renderer: structlog.types.Processor = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(
            colors=stream.isatty(), exception_formatter=structlog.dev.plain_traceback
        )

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        context_class=dict,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    handler = logging.StreamHandler(stream)
    handler.set_name(_HANDLER_NAME)
    # On the handler too: uvicorn's loggers have a level of their own.
    handler.setLevel(level)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared_processors,
            processors=[structlog.stdlib.ProcessorFormatter.remove_processors_meta, renderer],
        )
    )

    # Only our own handler is replaced: others, such as pytest's, stay.
    root = logging.getLogger()
    for old in [h for h in root.handlers if h.get_name() == _HANDLER_NAME]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(level)
    logging.captureWarnings(True)

    _take_over_library_loggers()


def _take_over_library_loggers() -> None:
    """Leave the root handler as the only one that writes the libraries' lines."""
    # The uvicorn command installs handlers before it imports the app. A logger
    # that has none is left alone: --no-access-log is exactly that, no handler
    # and no propagation.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        if logger.handlers:
            logger.handlers.clear()
            logger.propagate = True

    # With database.echo, SQLAlchemy adds a plain stdout handler when it creates
    # the engine, unless this logger already has one.
    engine_logger = logging.getLogger("sqlalchemy.engine.Engine")
    if not engine_logger.handlers:
        engine_logger.addHandler(logging.NullHandler())


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)
