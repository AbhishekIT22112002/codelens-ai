"""Structured logging.

structlog renders either machine-readable JSON (``LOG_JSON=true``, the default, used in
containers) or a colourised console stream (local development). Standard-library loggers
(uvicorn, sqlalchemy, celery, third-party libraries) are routed through the exact same
processor chain via :class:`structlog.stdlib.ProcessorFormatter`, so every line in the
log stream has the same shape.

Every event carries ``timestamp``, ``level``, ``logger`` and — inside a request or a
worker task — ``request_id``.

Usage::

    from app.core.logging import get_logger

    logger = get_logger(__name__)
    logger.info("analysis_started", repository_id=str(repo.id), head_sha=sha)
"""

from __future__ import annotations

import logging
import sys
import uuid
from contextvars import ContextVar
from typing import Any, Final

import orjson
import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from app.core.config import settings

__all__ = [
    "bind_request_context",
    "clear_request_context",
    "configure_logging",
    "get_logger",
    "get_request_id",
    "new_request_id",
    "request_id_ctx",
]

#: Correlation id for the in-flight HTTP request or Celery task.
request_id_ctx: ContextVar[str | None] = ContextVar("codelens_request_id", default=None)

_CONFIGURED: bool = False

#: stdlib loggers whose own handlers we remove so their records flow through structlog.
_HIJACKED_LOGGERS: Final[tuple[str, ...]] = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "gunicorn",
    "gunicorn.error",
    "gunicorn.access",
    "fastapi",
    "celery",
    "celery.app.trace",
    "alembic",
)

#: Chatty third-party loggers pinned to a higher level.
_QUIET_LOGGERS: Final[dict[str, int]] = {
    "httpx": logging.WARNING,
    "httpcore": logging.WARNING,
    "urllib3": logging.WARNING,
    "asyncio": logging.WARNING,
    "watchfiles": logging.WARNING,
    "amqp": logging.WARNING,
    "kombu": logging.WARNING,
    "qdrant_client": logging.WARNING,
    "git": logging.WARNING,
}


def _json_dumps(obj: Any, *, default: Any = None, **_: Any) -> str:
    """orjson-backed serializer for :class:`structlog.processors.JSONRenderer`."""
    return orjson.dumps(obj, default=default or _json_default).decode("utf-8")


def _json_default(obj: Any) -> str:
    """Last-resort coercion for values orjson cannot serialise natively."""
    return str(obj)


def _add_request_id(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    """Inject the current correlation id when one is bound."""
    request_id = request_id_ctx.get()
    if request_id and "request_id" not in event_dict:
        event_dict["request_id"] = request_id
    return event_dict


def _add_service_context(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """Stamp every event with the service name and environment."""
    event_dict.setdefault("service", settings.app_name)
    event_dict.setdefault("environment", settings.environment)
    return event_dict


def _shared_processors() -> list[Processor]:
    """Processors applied to both structlog and standard-library records."""
    return [
        structlog.contextvars.merge_contextvars,
        _add_request_id,
        _add_service_context,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.UnicodeDecoder(),
    ]


def _supports_colour() -> bool:
    """True when stdout is an interactive terminal that can render ANSI colours."""
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):  # pragma: no cover - closed/odd streams
        return False


def _build_renderer(json_logs: bool) -> list[Processor]:
    """Final processors of the formatter chain (exception rendering + renderer)."""
    if json_logs:
        return [
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(serializer=_json_dumps),
        ]
    return [
        structlog.dev.ConsoleRenderer(colors=_supports_colour(), sort_keys=False),
    ]


def configure_logging(
    *,
    level: str | int | None = None,
    json_logs: bool | None = None,
    force: bool = False,
) -> None:
    """Configure structlog and the standard-library logging bridge.

    Idempotent: repeated calls are ignored unless ``force=True`` (used by tests).

    Args:
        level: Override for ``settings.log_level``.
        json_logs: Override for ``settings.log_json``.
        force: Reconfigure even if logging was already set up.
    """
    global _CONFIGURED
    if _CONFIGURED and not force:
        return

    resolved_level = _resolve_level(level if level is not None else settings.log_level)
    use_json = settings.log_json if json_logs is None else json_logs
    shared = _shared_processors()

    if force:
        structlog.reset_defaults()

    structlog.configure(
        processors=[
            *shared,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=not force,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            *_build_renderer(use_json),
        ],
    )

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(resolved_level)

    for name in _HIJACKED_LOGGERS:
        stdlib_logger = logging.getLogger(name)
        stdlib_logger.handlers.clear()
        stdlib_logger.propagate = True

    for name, quiet_level in _QUIET_LOGGERS.items():
        logging.getLogger(name).setLevel(quiet_level)

    sql_level = logging.INFO if settings.debug else logging.WARNING
    logging.getLogger("sqlalchemy.engine").setLevel(sql_level)
    logging.getLogger("sqlalchemy.pool").setLevel(logging.WARNING)

    logging.captureWarnings(True)

    _CONFIGURED = True


def _resolve_level(level: str | int) -> int:
    """Translate a level name or number into a :mod:`logging` level integer."""
    if isinstance(level, int):
        return level
    resolved = logging.getLevelName(str(level).upper())
    return resolved if isinstance(resolved, int) else logging.INFO


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a bound structlog logger, configuring logging on first use.

    Args:
        name: Logger name; pass ``__name__`` from the calling module.
    """
    if not _CONFIGURED:
        configure_logging()
    return structlog.stdlib.get_logger(name)


def new_request_id() -> str:
    """Generate a fresh correlation id."""
    return uuid.uuid4().hex


def get_request_id() -> str | None:
    """Return the correlation id bound to the current context, if any."""
    return request_id_ctx.get()


def bind_request_context(request_id: str | None = None, **kw: Any) -> str:
    """Bind a correlation id (and any extra key/values) to the logging context.

    Args:
        request_id: Existing id — for example the ``X-Request-ID`` header or the Celery
            task id. A new one is generated when omitted.
        **kw: Extra key/value pairs merged into every subsequent log event
            (``user_id``, ``repository_id``, ``job_id``, ...). ``None`` values are
            dropped so they never pollute the log stream.

    Returns:
        The correlation id that is now bound.
    """
    resolved = request_id or new_request_id()
    request_id_ctx.set(resolved)
    extras = {key: value for key, value in kw.items() if value is not None}
    structlog.contextvars.bind_contextvars(request_id=resolved, **extras)
    return resolved


def clear_request_context() -> None:
    """Drop every value bound by :func:`bind_request_context`."""
    structlog.contextvars.clear_contextvars()
    request_id_ctx.set(None)
