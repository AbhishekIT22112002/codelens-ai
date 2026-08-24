"""Database engine, session factory and session helpers.

The API and the Celery workers share one synchronous SQLAlchemy 2.0 engine. FastAPI
endpoints that touch the database are declared with ``def`` (Starlette runs them in a
threadpool) and take the :func:`get_db` dependency; workers use the
:func:`session_scope` context manager, which commits on success and rolls back on
failure.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from typing import Any, Final
from uuid import UUID

import orjson
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool, StaticPool

from app.core.config import settings
from app.core.logging import get_logger

__all__ = [
    "SessionLocal",
    "check_database",
    "create_db_engine",
    "dispose_engine",
    "engine",
    "get_db",
    "session_scope",
]

logger = get_logger(__name__)

#: Recycle pooled connections before typical proxy/idle timeouts kick in.
POOL_RECYCLE_SECONDS: Final[int] = 1800
#: How long to wait for a free connection before failing loudly.
POOL_TIMEOUT_SECONDS: Final[int] = 30


def _json_default(obj: Any) -> Any:
    """Coerce values orjson cannot serialise natively into JSON-friendly ones."""
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (datetime, date, time)):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serialisable")


def _json_serializer(value: Any) -> str:
    """Serialize JSONB payloads with orjson (faster and stricter than stdlib json)."""
    return orjson.dumps(value, default=_json_default).decode("utf-8")


def _json_deserializer(value: str | bytes) -> Any:
    """Deserialize JSONB payloads with orjson."""
    return orjson.loads(value)


def _engine_options(url: str) -> dict[str, Any]:
    """Build ``create_engine`` keyword arguments appropriate for the target dialect."""
    options: dict[str, Any] = {
        "future": True,
        "pool_pre_ping": True,
        "echo": settings.debug and not settings.is_production,
        "json_serializer": _json_serializer,
        "json_deserializer": _json_deserializer,
    }

    if url.startswith("sqlite"):
        # Used by the unit-test suite. SQLite's pools do not accept sizing arguments.
        options["connect_args"] = {"check_same_thread": False}
        options["poolclass"] = StaticPool if ":memory:" in url else NullPool
        return options

    options.update(
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_recycle=POOL_RECYCLE_SECONDS,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        connect_args={"application_name": settings.app_name.replace(" ", "-").lower()},
    )
    return options


def create_db_engine(url: str | None = None) -> Engine:
    """Create a new :class:`~sqlalchemy.Engine`.

    Args:
        url: SQLAlchemy URL. Defaults to ``settings.sqlalchemy_url``.
    """
    resolved = url or settings.sqlalchemy_url
    return create_engine(resolved, **_engine_options(resolved))


#: Process-wide engine shared by the API and the workers.
engine: Engine = create_db_engine()

#: Session factory. ``expire_on_commit=False`` keeps ORM objects usable after commit,
#: which matters for returning models from a worker or a request handler.
SessionLocal: sessionmaker[Session] = sessionmaker(
    bind=engine,
    class_=Session,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
    future=True,
)


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped :class:`Session`.

    The session is always closed. Endpoints are responsible for committing; the
    exception handlers in ``app/main.py`` roll back on error.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional session for Celery tasks and scripts.

    Commits when the block exits normally, rolls back on any exception, and always
    closes the session.

    Example::

        with session_scope() as db:
            job = db.get(AnalysisJob, job_id)
            job.status = JobStatus.RUNNING
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def check_database() -> bool:
    """Return ``True`` when the database answers a trivial query.

    Used by ``GET /health/ready``. Never raises.
    """
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except SQLAlchemyError as exc:
        logger.warning("database_health_check_failed", error=str(exc))
        return False
    except Exception as exc:  # pragma: no cover - driver-level failures
        logger.warning("database_health_check_error", error=str(exc))
        return False


def dispose_engine() -> None:
    """Close every pooled connection (application shutdown, worker fork, tests)."""
    engine.dispose()
    logger.debug("database_engine_disposed")
