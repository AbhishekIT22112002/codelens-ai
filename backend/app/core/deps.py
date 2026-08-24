"""Shared non-HTTP client factories.

These are process-wide singletons (cached with :func:`functools.lru_cache`) used by the
API, the workers and the health probes. HTTP-request-scoped dependencies such as
``get_current_user`` live in ``app/api/deps.py``.

Both clients degrade gracefully: a missing or unreachable Qdrant yields ``None`` so that
semantic search can fall back to keyword search (build-contract §15).
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final

import redis

from app.core.config import settings
from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from qdrant_client import QdrantClient

__all__ = [
    "check_qdrant",
    "check_redis",
    "close_clients",
    "get_qdrant_client",
    "get_redis",
]

logger = get_logger(__name__)

#: Socket timeouts (seconds) for the shared Redis client.
REDIS_TIMEOUT_SECONDS: Final[float] = 5.0
#: Request timeout (seconds) for the shared Qdrant client.
QDRANT_TIMEOUT_SECONDS: Final[int] = 20


@lru_cache(maxsize=1)
def get_redis() -> redis.Redis:
    """Return the shared Redis client.

    Uses ``decode_responses=True``: every value read back is a ``str``. The connection
    is lazy — constructing the client never touches the network.
    """
    client: redis.Redis = redis.Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        socket_keepalive=True,
        health_check_interval=30,
        retry_on_timeout=True,
    )
    return client


@lru_cache(maxsize=1)
def get_qdrant_client() -> QdrantClient | None:
    """Return the shared Qdrant client, or ``None`` when unavailable.

    ``None`` is returned when ``QDRANT_URL`` is unset, when ``qdrant-client`` is not
    installed, or when the client cannot be constructed. Callers must treat ``None`` as
    "vector search disabled" rather than as an error.
    """
    if not settings.qdrant_url:
        logger.info("qdrant_disabled", reason="qdrant_url_not_configured")
        return None

    try:
        from qdrant_client import QdrantClient as _QdrantClient
    except ImportError as exc:
        logger.warning("qdrant_client_unavailable", error=str(exc))
        return None

    try:
        client = _QdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key,
            timeout=QDRANT_TIMEOUT_SECONDS,
            prefer_grpc=False,
        )
    except Exception as exc:  # pragma: no cover - depends on the environment
        logger.warning("qdrant_client_init_failed", url=settings.qdrant_url, error=str(exc))
        return None

    logger.info("qdrant_client_ready", url=settings.qdrant_url)
    return client


def check_redis() -> bool:
    """Return ``True`` when Redis answers ``PING``. Never raises."""
    try:
        return bool(get_redis().ping())
    except Exception as exc:
        logger.warning("redis_health_check_failed", error=str(exc))
        return False


def check_qdrant() -> bool:
    """Return ``True`` when Qdrant is configured and reachable. Never raises."""
    client = get_qdrant_client()
    if client is None:
        return False
    try:
        client.get_collections()
        return True
    except Exception as exc:
        logger.warning("qdrant_health_check_failed", error=str(exc))
        return False


def close_clients() -> None:
    """Close the cached clients and clear the caches (shutdown / worker fork / tests)."""
    _close_cached(get_redis, "redis")
    _close_cached(get_qdrant_client, "qdrant")


def _close_cached(factory: Any, name: str) -> None:
    """Close a cached client if it was ever created, then clear its cache."""
    cache_info = factory.cache_info()
    if cache_info.currsize:
        client = factory()
        if client is not None:
            try:
                client.close()
            except Exception as exc:  # pragma: no cover - best effort
                logger.warning("client_close_failed", client=name, error=str(exc))
    factory.cache_clear()
