"""Distributed job locking over Redis (ADR-0006, ADR-0007).

The idempotency key (``app.workers.idempotency``) stops duplicate *rows*. This module
stops duplicate *work*: two workers that both legitimately hold a delivery for
``repository + head sha`` must not clone, parse and prompt an LLM twice for the same
commit. ``JobRepo.claim`` guards the same thing at the row level; the two are
complementary -- Redis is fast and prevents the wasted work, the row is durable and makes
the lock recoverable after a crash.

**Why the owner token matters.** A lock with a TTL and no owner is a footgun. Worker A
takes the lock, stalls past the TTL, the lock expires, worker B takes it -- and then
worker A finishes and issues ``DEL``, deleting *B's* lock and letting a third worker in.
So :meth:`JobLock.acquire` writes a random token as the value and
:meth:`JobLock.release` compares before deleting, atomically. The same comparison guards
:meth:`JobLock.extend`, which a long analysis should call between stages so a slow clone
never lets a second worker in behind it.

**Why it degrades instead of failing.** If Redis is unreachable the lock becomes a no-op
and logs loudly. That is a deliberate trade: mutual exclusion is an optimisation here, but
availability is the product. The idempotency key and the ``UNIQUE(pull_request_id,
head_sha)`` constraint on ``pr_analyses`` still prevent duplicate *results*; the worst a
degraded lock costs is duplicated compute, and the alternative -- refusing to analyse
anything while the cache is down -- is strictly worse.

Usage::

    with JobLock.for_analysis(job.repository_id, job.commit_sha) as lock:
        run_pull_request_analysis(db, job)
        lock.extend()  # between expensive stages
"""

from __future__ import annotations

import secrets
import time
from types import TracebackType
from typing import TYPE_CHECKING, Any, Final

from redis.exceptions import RedisError, WatchError

from app.core.errors import ConflictError
from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    import uuid

    import redis

__all__ = [
    "DEFAULT_LOCK_TTL_SECONDS",
    "LOCK_KEY_PREFIX",
    "JobLock",
    "LockNotAcquired",
    "analysis_lock_key",
]

logger = get_logger(__name__)

#: Key namespace, so lock keys never collide with the rate limiter or the token cache.
LOCK_KEY_PREFIX: Final[str] = "codelens:lock"

#: Default lock lifetime. Matches ``JobRepo.DEFAULT_LOCK_TTL_SECONDS`` so the Redis lock
#: and the ``analysis_jobs.lock_expires_at`` column expire together, which is what lets
#: ``codelens.reap_stale_jobs`` requeue a crashed worker's job without stepping on a live
#: one.
DEFAULT_LOCK_TTL_SECONDS: Final[float] = 900.0

#: Compare-and-delete. Releasing a lock we no longer own would free somebody else's.
_RELEASE_LUA: Final[str] = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

#: Compare-and-extend. Same reasoning: never push out a TTL we do not own.
_EXTEND_LUA: Final[str] = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""


class LockNotAcquired(ConflictError):
    """Another worker holds the lock for this analysis.

    A :class:`~app.core.errors.ConflictError`, so if it ever escapes to the API it
    renders as a 409 rather than a 500 -- "somebody else is already doing this" is a
    conflict, not a bug.
    """

    code = "lock_not_acquired"
    message = "Another worker is already processing this analysis."


def analysis_lock_key(repository_id: uuid.UUID | str, head_sha: str) -> str:
    """Return the canonical lock key for one repository at one commit.

    Format: ``codelens:lock:analysis:{repository_id}:{head_sha}``. Both an index job and
    a pull-request analysis of the same commit contend for this key on purpose -- they
    would clone and parse the same tree.

    Args:
        repository_id: The repository being analysed.
        head_sha: The head commit.

    Returns:
        The namespaced key.
    """
    return f"{LOCK_KEY_PREFIX}:analysis:{repository_id}:{str(head_sha or '').strip().lower()}"


class JobLock:
    """A Redis distributed lock with an owner token, a TTL and a safe release.

    Args:
        redis_client: The client to use. ``None`` resolves the shared client from
            :func:`app.core.deps.get_redis` lazily, so constructing a lock never touches
            the network and importing this module never opens a connection.
        key: The full Redis key. Build analysis keys with :func:`analysis_lock_key` or
            use :meth:`for_analysis`.
        ttl: Lifetime in seconds. Must exceed the longest stage that runs without an
            :meth:`extend` call.
        owner: Owner token. Defaults to a fresh 128-bit random value, which is what makes
            :meth:`release` safe; pass one only to reattach to a lock this process took.
        blocking_timeout: Seconds to keep retrying :meth:`acquire`. ``0`` (the default)
            fails fast, which is what a worker wants -- the job row keeps the work, so
            backing off costs nothing.
        retry_interval: Seconds between attempts while blocking.
    """

    __slots__ = (
        "_acquired",
        "_blocking_timeout",
        "_degraded",
        "_key",
        "_redis",
        "_retry_interval",
        "_scripts",
        "_token",
        "_ttl",
    )

    def __init__(
        self,
        redis_client: redis.Redis | None,
        key: str,
        ttl: float = DEFAULT_LOCK_TTL_SECONDS,
        *,
        owner: str | None = None,
        blocking_timeout: float = 0.0,
        retry_interval: float = 0.2,
    ) -> None:
        self._redis = redis_client
        self._key = str(key)
        self._ttl = max(float(ttl), 1.0)
        self._token = owner or secrets.token_hex(16)
        self._blocking_timeout = max(float(blocking_timeout), 0.0)
        self._retry_interval = max(float(retry_interval), 0.01)
        self._acquired = False
        self._degraded = False
        self._scripts: dict[str, Any] = {}

    # -------------------------------------------------------------- construction --

    @classmethod
    def for_analysis(
        cls,
        repository_id: uuid.UUID | str,
        head_sha: str,
        *,
        redis_client: redis.Redis | None = None,
        ttl: float = DEFAULT_LOCK_TTL_SECONDS,
        blocking_timeout: float = 0.0,
        retry_interval: float = 0.2,
    ) -> JobLock:
        """Build the lock guarding one repository at one commit.

        Args:
            repository_id: The repository being analysed.
            head_sha: The head commit.
            redis_client: Client override; defaults to the shared client.
            ttl: Lock lifetime in seconds.
            blocking_timeout: Seconds to keep retrying before giving up.
            retry_interval: Seconds between attempts while blocking.

        Returns:
            An unacquired :class:`JobLock`.
        """
        return cls(
            redis_client,
            analysis_lock_key(repository_id, head_sha),
            ttl,
            blocking_timeout=blocking_timeout,
            retry_interval=retry_interval,
        )

    # ------------------------------------------------------------------- state --

    @property
    def key(self) -> str:
        """The Redis key this lock guards."""
        return self._key

    @property
    def owner(self) -> str:
        """The random token written as the lock's value."""
        return self._token

    @property
    def ttl(self) -> float:
        """Lock lifetime in seconds."""
        return self._ttl

    @property
    def acquired(self) -> bool:
        """Whether :meth:`acquire` last succeeded and :meth:`release` has not run."""
        return self._acquired

    @property
    def degraded(self) -> bool:
        """Whether Redis was unavailable and this became a no-op lock."""
        return self._degraded

    def __repr__(self) -> str:
        return (
            f"JobLock(key={self._key!r}, acquired={self._acquired!r}, "
            f"degraded={self._degraded!r})"
        )

    # ------------------------------------------------------------------ redis --

    def _client(self) -> redis.Redis:
        """Return the Redis client, resolving the shared one on first use."""
        if self._redis is None:
            from app.core.deps import get_redis

            self._redis = get_redis()
        return self._redis

    def _degrade(self, operation: str, exc: Exception) -> None:
        """Record that Redis failed and log it loudly (this is an availability event)."""
        self._degraded = True
        logger.warning(
            "job_lock_degraded",
            key=self._key,
            operation=operation,
            error=str(exc),
            impact="mutual exclusion disabled; idempotency key still prevents duplicate results",
        )

    # ---------------------------------------------------------------- acquire --

    def acquire(self) -> bool:
        """Take the lock, or report that somebody else holds it.

        ``SET key <random token> NX PX <ttl>`` -- one atomic round trip. With
        ``blocking_timeout`` the attempt is repeated until the deadline.

        Returns:
            ``True`` when the lock is held (including the degraded no-op case, where
            availability is chosen over exclusion -- check :attr:`degraded` to tell them
            apart).
        """
        deadline = time.monotonic() + self._blocking_timeout
        ttl_ms = int(self._ttl * 1000)

        while True:
            try:
                won = bool(self._client().set(self._key, self._token, nx=True, px=ttl_ms))
            except (RedisError, OSError) as exc:
                self._degrade("acquire", exc)
                self._acquired = True
                return True

            if won:
                self._acquired = True
                self._degraded = False
                logger.debug("job_lock_acquired", key=self._key, ttl=self._ttl)
                return True

            if time.monotonic() >= deadline:
                logger.info("job_lock_contended", key=self._key)
                self._acquired = False
                return False

            time.sleep(min(self._retry_interval, max(deadline - time.monotonic(), 0.0)))

    # ---------------------------------------------------------------- release --

    def release(self) -> bool:
        """Release the lock, but only if this instance still owns it.

        Compare-and-delete, so a lock whose TTL expired and was re-acquired by another
        worker is never released by the first. Never raises: release runs in ``finally``
        blocks, and a failure there must not mask the exception that got us there.

        Returns:
            ``True`` when this call actually deleted the lock.
        """
        if not self._acquired:
            return False
        self._acquired = False

        if self._degraded:
            return False

        try:
            deleted = self._eval(_RELEASE_LUA, self._key, [self._token])
        except (RedisError, OSError) as exc:
            self._degrade("release", exc)
            return False

        if deleted:
            logger.debug("job_lock_released", key=self._key)
        else:
            # The TTL beat us: somebody else may already be running this analysis.
            logger.warning(
                "job_lock_expired_before_release",
                key=self._key,
                ttl=self._ttl,
                hint="stage exceeded the lock TTL; call extend() between stages",
            )
        return bool(deleted)

    # ----------------------------------------------------------------- extend --

    def extend(self, ttl: float | None = None) -> bool:
        """Push the lock's expiry out, if this instance still owns it.

        Call between stages of a long analysis. A clone of a large repository plus a full
        parse can outrun a fixed TTL, and the fix is to keep proving liveness rather than
        to set a TTL so long that a crashed worker wedges the repository until someone
        notices.

        Args:
            ttl: New lifetime in seconds from now. Defaults to the lock's own TTL.

        Returns:
            ``True`` when the TTL was refreshed. ``False`` when the lock was lost -- the
            caller should treat that as "another worker may now be running this".
        """
        if not self._acquired:
            return False
        if self._degraded:
            return True

        lifetime_ms = int(max(float(ttl if ttl is not None else self._ttl), 1.0) * 1000)
        try:
            extended = self._eval(_EXTEND_LUA, self._key, [self._token, lifetime_ms])
        except (RedisError, OSError) as exc:
            self._degrade("extend", exc)
            return True

        if not extended:
            logger.warning("job_lock_lost", key=self._key, hint="TTL expired mid-analysis")
        return bool(extended)

    # ------------------------------------------------------------------ lua --

    def _eval(self, script: str, key: str, args: list[Any]) -> int:
        """Run one compare-and-act script, falling back to a WATCH transaction.

        Some managed Redis proxies and lightweight test doubles refuse ``EVAL``. The
        fallback keeps the compare-and-act atomic by optimistically watching the key, so
        correctness never depends on scripting being available.

        Args:
            script: The Lua source.
            key: The single key the script touches.
            args: ``ARGV`` values -- ``[token]`` or ``[token, ttl_ms]``.

        Returns:
            ``1`` when the guarded command ran, ``0`` when the token did not match.
        """
        client = self._client()
        try:
            registered = self._scripts.get(script)
            if registered is None:
                registered = client.register_script(script)
                self._scripts[script] = registered
            return int(registered(keys=[key], args=args) or 0)
        except RedisError:
            self._scripts.pop(script, None)
            return self._watch_fallback(client, key, args)

    def _watch_fallback(self, client: redis.Redis, key: str, args: list[Any]) -> int:
        """Compare-and-act via ``WATCH``/``MULTI`` when ``EVAL`` is unavailable.

        ``WATCH`` aborts the transaction if the key changed after it was read, which
        preserves the compare-and-act guarantee without scripting.
        """
        expected = str(args[0])
        pexpire_ms = int(args[1]) if len(args) > 1 else None
        results: list[Any] = []
        with client.pipeline(transaction=True) as pipe:
            try:
                pipe.watch(key)
                if str(pipe.get(key) or "") != expected:
                    pipe.unwatch()
                    return 0
                pipe.multi()
                if pexpire_ms is None:
                    pipe.delete(key)
                else:
                    pipe.pexpire(key, pexpire_ms)
                results = list(pipe.execute() or [])
            except WatchError:
                # Somebody changed the key between the read and the write: not ours.
                return 0
        return int(bool(results and results[0]))

    # -------------------------------------------------------- context manager --

    def __enter__(self) -> JobLock:
        """Acquire the lock or raise :class:`LockNotAcquired`."""
        if not self.acquire():
            raise LockNotAcquired(
                "Another worker is already processing this analysis.",
                details={"lock_key": self._key},
            )
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Release the lock, whatever happened inside the block."""
        self.release()
