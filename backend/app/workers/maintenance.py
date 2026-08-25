"""Housekeeping the beat schedule runs: reaping, clone cleanup and snapshot pruning.

Three slow leaks would eventually take CodeLens down, and each has a sweep here.

**Jobs leak liveness.** Redis is not a durable broker (ADR-0006): the durable record is
the ``analysis_jobs`` row. A worker killed mid-analysis leaves a row in ``PARSING`` with a
lock nobody will ever release, and a task that was queued but never delivered leaves a row
in ``QUEUED`` forever. :func:`reap_stale_jobs` finds both -- the lock expiry and the
``updated_at`` cutoff are two different symptoms of the same crash -- and either requeues
them or, when the retry budget is spent, dead-letters them so an operator sees a bounded
failure instead of an infinite retry.

**Clones leak disk.** Every analysis clones a repository under ``CLONE_DIR``. A crash
skips the cleanup, and the volume fills silently until the next clone fails.
:func:`cleanup_clones` enforces an age budget *and* a total-size budget, oldest first.

**Snapshots leak rows and vectors.** Each ``repository_versions`` row owns its own copy of
the file, symbol and relationship tables plus a slice of the Qdrant collection (ADR-0010).
An actively analysed repository accumulates them fast. :func:`prune_old_versions` drops
the superseded ones and the vectors that went with them, keeping the two stores from
drifting apart.

Every function here is a plain function taking explicit arguments and returning a small
stats dict, so each is unit-testable without a broker and the Celery tasks in
``app.workers.tasks`` stay thin wrappers that only log what came back.

**Ordering rule.** :func:`reap_stale_jobs` never dispatches. It returns the jobs that need
re-enqueuing under ``"redispatch"`` so the caller can commit *first* and dispatch *after* --
the same race that governs the webhook path (see ``app.workers.idempotency``).
"""

from __future__ import annotations

import shutil
import stat
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select

from app.core.config import settings
from app.core.logging import get_logger
from app.core.metrics import JOBS_IN_FLIGHT
from app.models.analysis_job import AnalysisJob
from app.models.enums import JobStatus
from app.models.repository import Repository
from app.repositories.base import redact_error
from app.repositories.job import JobRepo
from app.repositories.version import DEFAULT_VERSIONS_KEPT, VersionRepo

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

__all__ = [
    "DEFAULT_MAX_CLONE_AGE_HOURS",
    "DEFAULT_MAX_CLONE_TOTAL_GB",
    "DEFAULT_REAP_LIMIT",
    "DEFAULT_STALE_AFTER_SECONDS",
    "CloneEntry",
    "cleanup_clones",
    "prune_old_versions",
    "reap_stale_jobs",
    "release_in_flight",
]

logger = get_logger(__name__)

#: A job untouched for this long is presumed abandoned. Comfortably longer than the
#: slowest legitimate stage, so a live analysis is never reaped out from under itself.
DEFAULT_STALE_AFTER_SECONDS: Final[int] = 1800

#: Rows one reaper pass will touch, so the beat task stays bounded on a bad day.
DEFAULT_REAP_LIMIT: Final[int] = 100

#: Clones older than this are removed regardless of the size budget.
DEFAULT_MAX_CLONE_AGE_HOURS: Final[float] = 6.0

#: Total size budget for ``CLONE_DIR``, in gigabytes.
DEFAULT_MAX_CLONE_TOTAL_GB: Final[float] = 20.0

#: Grace period on top of the analysis timeout. A directory touched more recently than
#: this is assumed to belong to a running analysis and is never deleted, even to get under
#: the size budget -- deleting a working tree mid-parse turns a slow job into a corrupt one.
_CLONE_GRACE_SECONDS: Final[int] = 300

_BYTES_PER_GB: Final[int] = 1024**3

#: ``shutil.rmtree`` renamed its error callback from ``onerror`` to ``onexc`` in 3.12.
#: Build contract section 0 requires this code to run on 3.11 as well, so the keyword is
#: resolved once at import time instead of branching at every call site.
_RMTREE_ERROR_KWARG: Final[str] = "onexc" if sys.version_info >= (3, 12) else "onerror"

try:  # pragma: no cover - exercised wherever the analyzer is installed
    from codelens_analyzer.git.repo import remove_tree as _analyzer_remove_tree
except ImportError:  # pragma: no cover - the analyzer is an optional install
    _analyzer_remove_tree = None


# ================================================================ stale jobs ====


def reap_stale_jobs(
    db: Session,
    *,
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
    limit: int = DEFAULT_REAP_LIMIT,
) -> dict[str, Any]:
    """Requeue or dead-letter jobs whose worker died holding them.

    A job is stale when its lock has expired (the worker crashed after claiming it) or
    when it simply has not been touched since the cutoff (the worker died before it ever
    claimed the row, or the task was never delivered). ``JobRepo.stale`` finds both.

    What happens then depends only on the retry budget:

    * **Attempts remain** -- the job is requeued: status back to ``QUEUED``, lock columns
      cleared, ``queued_at`` restamped so the new wait is measured honestly. Its id is
      returned under ``"redispatch"`` for the caller to enqueue after committing.
    * **Attempts exhausted** -- the job moves to ``DEAD_LETTER`` with the reason recorded
      on the row, which is what makes "never an infinite retry" true (ADR-0006).

    A requeued job that had already started is also released from ``JOBS_IN_FLIGHT``
    here: the gauge was incremented when it started and its worker is gone, so nothing
    else will ever decrement it.

    Args:
        db: An open session owned by the caller. **Not committed here.**
        stale_after_seconds: Age past which an untouched job is presumed abandoned.
        limit: Maximum jobs to touch in one pass.

    Returns:
        ``{"scanned", "requeued", "dead_lettered", "redispatch"}`` where ``redispatch`` is
        a list of ``(job_id, job_type)`` string pairs the caller must enqueue **after**
        committing.
    """
    jobs = JobRepo(db)
    cutoff = timedelta(seconds=max(int(stale_after_seconds), 1))
    stale = jobs.stale(cutoff, limit=limit)

    stats: dict[str, Any] = {
        "scanned": len(stale),
        "requeued": 0,
        "dead_lettered": 0,
        "redispatch": [],
    }
    if not stale:
        return stats

    now = datetime.now(tz=UTC)
    for job in stale:
        reason = _stale_reason(job, now)
        if int(job.attempt or 0) < int(job.max_attempts or 0):
            release_in_flight(job)
            jobs.requeue(job, reason=reason)
            stats["requeued"] += 1
            stats["redispatch"].append((str(job.id), job.job_type.value))
            logger.warning(
                "stale_job_requeued",
                job_id=str(job.id),
                repository_id=str(job.repository_id),
                job_type=job.job_type.value,
                attempt=job.attempt,
                max_attempts=job.max_attempts,
                reason=reason,
            )
            continue

        jobs.transition(
            job,
            JobStatus.DEAD_LETTER,
            stage="dead_letter",
            error=(
                f"Abandoned by its worker ({reason}) after "
                f"{job.attempt}/{job.max_attempts} attempts."
            ),
            error_type="StaleJob",
            locked_by=None,
            locked_at=None,
            lock_expires_at=None,
        )
        stats["dead_lettered"] += 1
        logger.error(
            "stale_job_dead_lettered",
            job_id=str(job.id),
            repository_id=str(job.repository_id),
            job_type=job.job_type.value,
            attempt=job.attempt,
            max_attempts=job.max_attempts,
            reason=reason,
        )

    return stats


def _stale_reason(job: AnalysisJob, now: datetime) -> str:
    """Classify *why* a job looks abandoned, for the log line and the stored error."""
    expires_at = job.lock_expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at < now:
            return "lock_expired"
    if job.status is JobStatus.QUEUED:
        return "never_started"
    return "untouched_past_cutoff"


def release_in_flight(job: AnalysisJob) -> None:
    """Decrement ``JOBS_IN_FLIGHT`` for a started job whose worker will never return.

    ``JobRepo.transition`` increments the gauge when a job first leaves ``QUEUED`` and
    decrements it on the way into a terminal status. A requeue is neither, so without this
    the gauge would ratchet upwards once per crashed worker until the process restarted.
    """
    if job.started_at is not None:
        JOBS_IN_FLIGHT.dec()


# =================================================================== clones ====


@dataclass(frozen=True, slots=True)
class CloneEntry:
    """One directory under ``CLONE_DIR``, measured.

    Attributes:
        path: The directory.
        size_bytes: Total size of everything beneath it.
        mtime: Newest modification time anywhere in the tree, as a Unix timestamp. The
            *newest* rather than the directory's own, because a clone being actively
            written to often has an old top-level mtime and fresh files inside it.
    """

    path: Path
    size_bytes: int
    mtime: float

    def age_seconds(self, now: float) -> float:
        """Seconds since anything in this tree was last written."""
        return max(now - self.mtime, 0.0)


def cleanup_clones(
    *,
    max_age_hours: float = DEFAULT_MAX_CLONE_AGE_HOURS,
    max_total_gb: float = DEFAULT_MAX_CLONE_TOTAL_GB,
    root: Path | str | None = None,
    grace_seconds: int | None = None,
) -> dict[str, Any]:
    """Delete stale repository clones until ``CLONE_DIR`` is inside its budgets.

    Two passes, in this order:

    1. **Age.** Anything untouched for longer than ``max_age_hours`` goes, whatever the
       total size. This is what actually keeps the volume flat in steady state.
    2. **Size.** If the remainder still exceeds ``max_total_gb``, the oldest survivors are
       removed until it does not.

    A directory touched within the grace period -- the analysis timeout plus five minutes
    -- is never removed by either pass. It almost certainly belongs to a running analysis,
    and deleting a working tree mid-parse converts a slow job into a corrupt one.

    Removal is Windows-safe: git marks pack files read-only, which makes a plain
    ``shutil.rmtree`` fail, so the read-only bit is cleared and the removal retried.

    Args:
        max_age_hours: Age budget, in hours.
        max_total_gb: Total size budget, in gigabytes.
        root: Directory to sweep. Defaults to ``settings.clone_path``.
        grace_seconds: Override for the in-flight grace period.

    Returns:
        ``{"root", "scanned", "removed", "failed", "protected", "bytes_before",
        "bytes_after", "bytes_freed"}``. Never raises: housekeeping must not take a
        beat worker down.
    """
    target = Path(root) if root is not None else settings.clone_path
    grace = int(
        grace_seconds
        if grace_seconds is not None
        else settings.analysis_timeout_seconds + _CLONE_GRACE_SECONDS
    )
    stats: dict[str, Any] = {
        "root": str(target),
        "scanned": 0,
        "removed": 0,
        "failed": 0,
        "protected": 0,
        "bytes_before": 0,
        "bytes_after": 0,
        "bytes_freed": 0,
    }

    entries = _scan_clone_root(target)
    if not entries:
        return stats

    now = time.time()
    max_age_seconds = max(float(max_age_hours), 0.0) * 3600.0
    budget_bytes = int(max(float(max_total_gb), 0.0) * _BYTES_PER_GB)

    stats["scanned"] = len(entries)
    stats["bytes_before"] = sum(entry.size_bytes for entry in entries)

    # Oldest first: both passes want the same order.
    entries.sort(key=lambda entry: entry.mtime)
    survivors: list[CloneEntry] = []
    total = stats["bytes_before"]

    for entry in entries:
        age = entry.age_seconds(now)
        if age < grace:
            stats["protected"] += 1
            survivors.append(entry)
            continue
        if age <= max_age_seconds:
            survivors.append(entry)
            continue
        total -= _drop(entry, stats, reason="age")

    for entry in survivors:
        if total <= budget_bytes:
            break
        if entry.age_seconds(now) < grace:
            continue
        total -= _drop(entry, stats, reason="size_budget")

    stats["bytes_after"] = max(total, 0)
    stats["bytes_freed"] = max(stats["bytes_before"] - stats["bytes_after"], 0)

    if stats["removed"] or stats["failed"]:
        logger.info(
            "clone_cleanup_complete",
            root=stats["root"],
            scanned=stats["scanned"],
            removed=stats["removed"],
            failed=stats["failed"],
            protected=stats["protected"],
            freed_mb=round(stats["bytes_freed"] / (1024 * 1024), 1),
        )
    return stats


def _drop(entry: CloneEntry, stats: dict[str, Any], *, reason: str) -> int:
    """Remove one clone directory and update ``stats``.

    Returns:
        The bytes actually reclaimed (``0`` when the removal failed).
    """
    if _remove_tree(entry.path):
        stats["removed"] += 1
        logger.debug("clone_removed", path=str(entry.path), reason=reason)
        return entry.size_bytes
    stats["failed"] += 1
    logger.warning("clone_remove_failed", path=str(entry.path), reason=reason)
    return 0


def _scan_clone_root(root: Path) -> list[CloneEntry]:
    """Measure every top-level directory under ``root``.

    Symlinks are skipped rather than followed: ``CLONE_DIR`` is ours, and a symlink in it
    would let a delete escape the directory we are supposed to be sweeping.
    """
    try:
        if not root.is_dir():
            return []
        children = list(root.iterdir())
    except OSError as exc:
        logger.warning("clone_root_unreadable", root=str(root), error=str(exc))
        return []

    entries: list[CloneEntry] = []
    for child in children:
        try:
            if child.is_symlink() or not child.is_dir():
                continue
        except OSError:  # pragma: no cover - racing removal
            continue
        size, mtime = _measure(child)
        entries.append(CloneEntry(path=child, size_bytes=size, mtime=mtime))
    return entries


def _measure(directory: Path) -> tuple[int, float]:
    """Return ``(total_bytes, newest_mtime)`` for one tree, tolerating races.

    Files that vanish mid-walk (another worker cleaning up, git repacking) are skipped
    rather than raised on -- this runs against a directory that is legitimately in use.
    """
    total = 0
    newest = 0.0
    try:
        newest = directory.stat().st_mtime
    except OSError:  # pragma: no cover - racing removal
        pass

    try:
        for entry in directory.rglob("*"):
            try:
                if entry.is_symlink():
                    continue
                info = entry.stat()
            except OSError:
                continue
            newest = max(newest, info.st_mtime)
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    except OSError:  # pragma: no cover - unreadable subdirectory mid-walk
        logger.debug("clone_measure_partial", path=str(directory))
    return total, newest


def _remove_tree(path: Path) -> bool:
    """Delete a directory tree, tolerating read-only files and Windows handle locks.

    Delegates to :func:`codelens_analyzer.git.repo.remove_tree` when the analyzer is
    installed -- it is the same code that cleans up after a clone -- and falls back to an
    equivalent local implementation so this module works standalone.

    Args:
        path: The directory to remove.

    Returns:
        ``True`` when the directory is gone.
    """
    if _analyzer_remove_tree is not None:
        try:
            return bool(_analyzer_remove_tree(path))
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("clone_remove_error", path=str(path), error=str(exc))
            return not path.exists()

    # The keyword name is chosen at import time for 3.11/3.12 compatibility, which no
    # ``rmtree`` overload can express statically.
    rmtree_kwargs: dict[str, Any] = {_RMTREE_ERROR_KWARG: _on_rmtree_error}
    for attempt in range(1, 4):
        try:
            shutil.rmtree(path, **rmtree_kwargs)  # type: ignore[call-overload]
        except Exception as exc:
            if attempt >= 3:
                logger.warning("clone_remove_error", path=str(path), error=str(exc))
                return not path.exists()
            time.sleep(0.15)
        else:
            return True
    return not path.exists()


def _on_rmtree_error(func: Any, path: str, _exc: Any) -> None:
    """Clear the read-only bit git sets on pack files, then retry the failed operation.

    ``func`` is whatever ``rmtree`` was doing (``os.unlink``, ``os.rmdir``,
    ``os.scandir``); re-invoking it after the ``chmod`` is the canonical Windows fix. The
    signature is the same under both ``onerror`` (3.11) and ``onexc`` (3.12+) -- only the
    third argument differs, and it is unused.
    """
    try:
        Path(path).chmod(stat.S_IWRITE | stat.S_IREAD)
    except OSError:  # pragma: no cover - the outer retry handles it
        return
    try:
        func(path)
    except OSError:  # pragma: no cover - the outer retry handles it
        pass


# ================================================================= versions ====


def prune_old_versions(
    db: Session,
    keep: int = DEFAULT_VERSIONS_KEPT,
    *,
    repository_ids: Sequence[uuid.UUID] | None = None,
    vector_store: Any = None,
) -> dict[str, Any]:
    """Drop superseded repository snapshots and the Qdrant points that went with them.

    ``VersionRepo.prune_old`` decides what may go: the newest ``keep`` snapshots, the
    current baseline and the latest fully indexed version are always retained, because
    deleting either of the last two would strand pull-request analysis (ADR-0016). The
    ``files``/``symbols``/``relationships`` rows follow through ``ON DELETE CASCADE``.

    The vectors do not cascade -- they live in Qdrant -- so every deleted version id is
    handed to :meth:`QdrantStore.delete_version` here. A missing or unreachable Qdrant is
    counted as *skipped* and logged once, never raised: the relational prune has already
    succeeded, and orphaned points are a cost, not a corruption (contract section 15).

    Args:
        db: An open session owned by the caller. **Not committed here.**
        keep: Snapshots to retain per repository.
        repository_ids: Restrict the sweep to these repositories. Defaults to every one.
        vector_store: A store to use instead of the shared one (tests, or a caller that
            already holds it).

    Returns:
        ``{"repositories", "versions_deleted", "vectors_deleted", "vectors_skipped",
        "vector_failures"}``.
    """
    stats: dict[str, Any] = {
        "repositories": 0,
        "versions_deleted": 0,
        "vectors_deleted": 0,
        "vectors_skipped": 0,
        "vector_failures": 0,
    }

    targets = list(repository_ids) if repository_ids is not None else _all_repository_ids(db)
    if not targets:
        return stats

    versions = VersionRepo(db)
    store = vector_store if vector_store is not None else _vector_store()
    deleted_ids: list[uuid.UUID] = []

    for repository_id in targets:
        stats["repositories"] += 1
        deleted_ids.extend(versions.prune_old(repository_id, keep=keep))

    stats["versions_deleted"] = len(deleted_ids)
    if not deleted_ids:
        return stats

    if store is None or not bool(getattr(store, "available", True)):
        # Semantic search already degrades to keyword search without Qdrant; leaving the
        # points behind is the same trade, and re-indexing overwrites them anyway.
        stats["vectors_skipped"] = len(deleted_ids)
        logger.info(
            "version_vectors_skipped",
            versions=len(deleted_ids),
            reason=getattr(store, "disabled_reason", None) or "vector_store_unavailable",
        )
        return stats

    for version_id in deleted_ids:
        try:
            removed = bool(store.delete_version(version_id))
        except Exception as exc:
            stats["vector_failures"] += 1
            logger.warning(
                "version_vectors_delete_failed",
                repository_version_id=str(version_id),
                error=str(redact_error(exc) or ""),
            )
            continue
        if removed:
            stats["vectors_deleted"] += 1
        else:
            stats["vector_failures"] += 1

    logger.info(
        "repository_versions_pruned",
        repositories=stats["repositories"],
        versions_deleted=stats["versions_deleted"],
        vectors_deleted=stats["vectors_deleted"],
        vectors_skipped=stats["vectors_skipped"],
        vector_failures=stats["vector_failures"],
    )
    return stats


def _all_repository_ids(db: Session) -> list[uuid.UUID]:
    """Return every repository id, newest first."""
    stmt = select(Repository.id).order_by(Repository.created_at.desc())
    return list(db.execute(stmt).scalars().all())


def _vector_store() -> Any:
    """Return the shared :class:`QdrantStore`, or ``None`` when it cannot be built.

    Imported lazily so this module -- and therefore the beat schedule -- does not drag
    ``qdrant-client`` into a process that only reaps jobs.
    """
    try:
        from app.services.ai.vector_store import get_vector_store

        return get_vector_store()
    except Exception as exc:  # pragma: no cover - depends on the environment
        logger.warning("vector_store_unavailable", error=str(exc))
        return None
