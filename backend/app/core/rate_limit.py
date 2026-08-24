"""Redis fixed-window rate limiting.

:class:`RateLimiter` implements a fixed-window counter with a single atomic Lua script
(``INCR`` + ``PEXPIRE`` + ``PTTL`` in one round trip), so concurrent workers cannot race
past the limit.

The limiter **fails open**: if Redis is unreachable the request is allowed and a warning
is logged. Availability of the product matters more than perfect throttling, and the
GitHub webhook path must never 500 because the cache is down.

FastAPI usage::

    @router.get("/search", dependencies=[Depends(rate_limit(30, 60))])
    def search(...): ...
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Final, cast

from fastapi import Request, Response
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.deps import get_redis
from app.core.errors import RateLimitError
from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    import redis

__all__ = [
    "RateLimitStatus",
    "RateLimiter",
    "get_rate_limiter",
    "rate_limit",
]

logger = get_logger(__name__)

#: Key namespace so limiter keys never collide with other Redis users.
KEY_PREFIX: Final[str] = "codelens:ratelimit"

#: Atomic fixed-window counter. KEYS[1] = counter key, ARGV[1] = window in milliseconds.
#: Returns {current_count, ttl_milliseconds}.
_FIXED_WINDOW_LUA: Final[str] = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {current, ttl}
"""


@dataclass(frozen=True, slots=True)
class RateLimitStatus:
    """Outcome of a single rate-limit check.

    Attributes:
        allowed: Whether the caller may proceed.
        remaining: Requests left in the current window (never negative).
        reset_at: UTC instant at which the window rolls over.
        limit: The limit that was applied (``0`` when unknown).
        degraded: True when the check failed open because Redis was unavailable.
    """

    allowed: bool
    remaining: int
    reset_at: datetime
    limit: int = 0
    degraded: bool = False

    @property
    def retry_after(self) -> int:
        """Whole seconds the caller should wait before retrying (at least 1)."""
        delta = (self.reset_at - datetime.now(UTC)).total_seconds()
        return max(1, math.ceil(delta))

    @property
    def reset_epoch(self) -> int:
        """``reset_at`` as a Unix timestamp — the value for ``X-RateLimit-Reset``."""
        return int(self.reset_at.timestamp())

    def headers(self) -> dict[str, str]:
        """Standard ``X-RateLimit-*`` response headers for this status."""
        values = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(max(self.remaining, 0)),
            "X-RateLimit-Reset": str(self.reset_epoch),
        }
        if not self.allowed:
            values["Retry-After"] = str(self.retry_after)
        return values


class RateLimiter:
    """Fixed-window rate limiter backed by Redis.

    Args:
        redis_client: Redis client to use. Defaults to the shared client from
            ``app.core.deps.get_redis``.
        fail_open: Allow requests when Redis errors out (the default and strongly
            recommended). Set to ``False`` for endpoints where throttling is a hard
            security requirement.
        prefix: Key namespace.
    """

    def __init__(
        self,
        redis_client: redis.Redis | None = None,
        *,
        fail_open: bool = True,
        prefix: str = KEY_PREFIX,
    ) -> None:
        self._redis = redis_client if redis_client is not None else get_redis()
        self._fail_open = fail_open
        self._prefix = prefix
        self._script: Any | None = None

    # ------------------------------------------------------------------ internals ----

    def _key(self, key: str, window_seconds: int) -> str:
        """Namespaced, window-bucketed counter key."""
        bucket = int(time.time()) // max(window_seconds, 1)
        return f"{self._prefix}:{key}:{window_seconds}:{bucket}"

    def _run_script(self, redis_key: str, window_ms: int) -> tuple[int, int]:
        """Execute the Lua counter, registering the script on first use."""
        if self._script is None:
            self._script = self._redis.register_script(_FIXED_WINDOW_LUA)
        raw = self._script(keys=[redis_key], args=[window_ms])
        current, ttl_ms = int(raw[0]), int(raw[1])
        return current, ttl_ms

    def _pipeline_fallback(self, redis_key: str, window_ms: int) -> tuple[int, int]:
        """INCR + PTTL pipeline for servers or test doubles that reject ``EVAL``.

        Only Redis 6-compatible commands are used (no ``PEXPIRE ... NX``). Setting the
        TTL is a second round trip, which is safe here because the counter key is
        already bucketed by wall-clock window — a lost race can only re-arm the same
        expiry, never widen the window.
        """
        pipe = self._redis.pipeline(transaction=True)
        pipe.incr(redis_key)
        pipe.pttl(redis_key)
        results = pipe.execute()
        current = int(results[0])
        ttl_ms = int(results[1])
        if ttl_ms < 0:
            self._redis.pexpire(redis_key, window_ms)
            ttl_ms = window_ms
        return current, ttl_ms

    # -------------------------------------------------------------------- public ----

    def check(self, key: str, limit: int, window_seconds: int) -> RateLimitStatus:
        """Consume one unit from ``key``'s window and report the resulting state.

        Args:
            key: Caller identity — for example ``"user:<uuid>:POST:/api/v1/analyze"``.
            limit: Maximum number of requests allowed per window.
            window_seconds: Window length in seconds.

        Returns:
            The :class:`RateLimitStatus`. When Redis is unavailable and ``fail_open`` is
            set, an allowing status with ``degraded=True`` is returned.
        """
        if limit <= 0:
            now = datetime.now(UTC)
            return RateLimitStatus(allowed=False, remaining=0, reset_at=now, limit=limit)

        window_seconds = max(int(window_seconds), 1)
        window_ms = window_seconds * 1000
        redis_key = self._key(key, window_seconds)

        try:
            try:
                current, ttl_ms = self._run_script(redis_key, window_ms)
            except RedisError:
                # NOSCRIPT, or a server/proxy that refuses EVAL — retry with a pipeline.
                self._script = None
                current, ttl_ms = self._pipeline_fallback(redis_key, window_ms)
        except Exception as exc:  # the limiter must never break a request
            self._script = None
            logger.warning(
                "rate_limit_backend_unavailable",
                key=key,
                error=str(exc),
                fail_open=self._fail_open,
            )
            reset_at = datetime.fromtimestamp(time.time() + window_seconds, tz=UTC)
            if self._fail_open:
                return RateLimitStatus(
                    allowed=True,
                    remaining=limit,
                    reset_at=reset_at,
                    limit=limit,
                    degraded=True,
                )
            return RateLimitStatus(
                allowed=False,
                remaining=0,
                reset_at=reset_at,
                limit=limit,
                degraded=True,
            )

        reset_at = datetime.fromtimestamp(time.time() + (ttl_ms / 1000.0), tz=UTC)
        allowed = current <= limit
        remaining = max(limit - current, 0)
        if not allowed:
            logger.info("rate_limit_exceeded", key=key, limit=limit, window=window_seconds)
        return RateLimitStatus(
            allowed=allowed,
            remaining=remaining,
            reset_at=reset_at,
            limit=limit,
        )

    def peek(self, key: str, limit: int, window_seconds: int) -> int:
        """Return the current count for ``key`` without consuming a unit."""
        try:
            raw = cast(
                "str | bytes | None",
                self._redis.get(self._key(key, max(int(window_seconds), 1))),
            )
        except Exception:  # observability helper, never fatal
            return 0
        return int(raw) if raw else 0

    def reset(self, key: str, window_seconds: int) -> None:
        """Delete the counter for ``key`` (administrative / test helper)."""
        try:
            self._redis.delete(self._key(key, max(int(window_seconds), 1)))
        except Exception as exc:  # pragma: no cover - best effort
            logger.warning("rate_limit_reset_failed", key=key, error=str(exc))


@lru_cache(maxsize=1)
def get_rate_limiter() -> RateLimiter:
    """Return the process-wide :class:`RateLimiter`."""
    return RateLimiter()


def _client_identity(request: Request) -> str:
    """Best-effort caller identity: authenticated user, else client IP."""
    user = getattr(request.state, "user", None)
    user_id = getattr(user, "id", None)
    if user_id is not None:
        return f"user:{user_id}"

    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return f"ip:{forwarded.split(',')[0].strip()}"
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return f"ip:{real_ip.strip()}"
    client = request.client
    return f"ip:{client.host}" if client else "ip:unknown"


def rate_limit(
    limit: int | None = None,
    window: int = 60,
    *,
    scope: str | None = None,
    fail_open: bool = True,
) -> Callable[[Request, Response], RateLimitStatus]:
    """Build a FastAPI dependency that enforces a fixed-window rate limit.

    Args:
        limit: Requests allowed per window. Defaults to
            ``settings.rate_limit_per_minute``.
        window: Window length in seconds.
        scope: Bucket name. Defaults to the request's method + path, so each endpoint
            gets its own budget. Pass an explicit scope to share one budget across
            several endpoints.
        fail_open: Allow the request when Redis is unavailable.

    Returns:
        A dependency callable that returns the :class:`RateLimitStatus` and sets the
        ``X-RateLimit-*`` response headers.

    Raises:
        RateLimitError: (from the dependency) when the caller exceeded the limit.
    """
    effective_limit = settings.rate_limit_per_minute if limit is None else limit
    effective_window = max(int(window), 1)

    def dependency(request: Request, response: Response) -> RateLimitStatus:
        bucket = scope or f"{request.method}:{request.url.path}"
        key = f"{_client_identity(request)}:{bucket}"
        limiter = get_rate_limiter() if fail_open else RateLimiter(fail_open=False)
        status = limiter.check(key, effective_limit, effective_window)

        for header, value in status.headers().items():
            response.headers[header] = value

        if not status.allowed:
            raise RateLimitError(
                f"Rate limit of {effective_limit} requests per {effective_window}s exceeded.",
                retry_after=status.retry_after,
                limit=status.limit,
                remaining=status.remaining,
                reset_at=status.reset_epoch,
            )
        return status

    return dependency
