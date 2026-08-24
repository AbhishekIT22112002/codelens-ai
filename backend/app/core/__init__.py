"""Cross-cutting infrastructure for the CodeLens backend.

Modules:
    ``config``      typed settings loaded from the environment / ``.env``
    ``logging``     structlog configuration, request-id context
    ``errors``      the :class:`~app.core.errors.CodeLensError` hierarchy
    ``db``          engine, ``SessionLocal``, ``get_db``, ``session_scope``
    ``security``    password hashing, JWTs, Fernet secrets, OAuth state
    ``celery_app``  the Celery application, queues and beat schedule
    ``rate_limit``  Redis fixed-window limiter + FastAPI dependency
    ``metrics``     Prometheus collectors and the ``/metrics`` renderer
    ``telemetry``   optional OpenTelemetry wiring
    ``deps``        shared Redis / Qdrant client factories
    ``pagination``  offset pagination for SQLAlchemy statements

Only the dependency-free essentials are re-exported here. Import everything else from
its module (``from app.core.db import get_db``) so that importing the package never
creates an engine, a Redis connection or a Celery app as a side effect.
"""

from __future__ import annotations

from app.core.config import Settings, get_settings, settings
from app.core.errors import (
    AnalysisError,
    AuthError,
    CodeLensError,
    ConflictError,
    ExternalServiceError,
    NotFoundError,
    PermanentError,
    PermissionDeniedError,
    RateLimitError,
    TransientError,
    ValidationError,
)
from app.core.logging import (
    bind_request_context,
    clear_request_context,
    configure_logging,
    get_logger,
    request_id_ctx,
)

__all__ = [
    "AnalysisError",
    "AuthError",
    "CodeLensError",
    "ConflictError",
    "ExternalServiceError",
    "NotFoundError",
    "PermanentError",
    "PermissionDeniedError",
    "RateLimitError",
    "Settings",
    "TransientError",
    "ValidationError",
    "bind_request_context",
    "clear_request_context",
    "configure_logging",
    "get_logger",
    "get_settings",
    "request_id_ctx",
    "settings",
]
