"""The Celery worker layer — where every expensive thing CodeLens does actually happens.

A webhook has milliseconds; a repository index has minutes (ADR-0006). So the HTTP layer
only ever verifies, persists and enqueues, and everything below is written for a world in
which workers are killed mid-flight, brokers redeliver, and GitHub sends the same delivery
three times.

Four modules, in dependency order:

``idempotency``
    :func:`~app.workers.idempotency.build_idempotency_key` and
    :func:`~app.workers.idempotency.get_or_create_job` — the sha256 of
    ``(job_type, repository, head sha, base sha)`` that collapses duplicate deliveries,
    re-runs and redeliveries onto one job row (ADR-0007).
``locking``
    :class:`~app.workers.locking.JobLock` — a Redis ``SET NX PX`` lock with a random owner
    token and a compare-and-delete release, so a lock whose TTL expired is never released
    by the worker that lost it. Degrades to a no-op when Redis is down: availability beats
    mutual exclusion, and the idempotency key still prevents duplicate *results*.
``maintenance``
    The plain functions behind the beat schedule — reaping abandoned jobs, sweeping stale
    clones, pruning superseded snapshots. Testable without a broker.
``tasks``
    The six tasks named in build contract section 9, plus
    :func:`~app.workers.tasks.dispatch_job` for callers that need to enqueue one.

Importing this package registers the tasks with the Celery app, which is what
``celery -A app.core.celery_app worker`` relies on. Nothing here imports the analysis
pipeline: the orchestrator, the GitHub publishers and the installation sync are all
resolved inside the task bodies, so a process that only *dispatches* work never pays for
tree-sitter, Qdrant and the LLM providers — and the import cycle back through
``app.services.github.webhook`` stays open.

**The ordering rule every caller must follow.** Create the job, **commit**, *then*
dispatch. Redis is faster than a PostgreSQL commit, so a task enqueued first can start,
fail to find its own row, and leave a job queued forever::

    job, created = get_or_create_job(db, job_type=..., repository=repo, commit_sha=sha)
    db.commit()
    if created:
        dispatch_job(job)
"""

from __future__ import annotations

from app.workers.idempotency import build_idempotency_key, get_or_create_job
from app.workers.locking import JobLock, LockNotAcquired, analysis_lock_key
from app.workers.tasks import (
    analyze_pull_request,
    cleanup_clones,
    dispatch_job,
    dispatch_job_id,
    index_repository,
    publish_review,
    reap_stale_jobs,
    sync_installation,
)

__all__ = [
    "JobLock",
    "LockNotAcquired",
    "analysis_lock_key",
    "analyze_pull_request",
    "build_idempotency_key",
    "cleanup_clones",
    "dispatch_job",
    "dispatch_job_id",
    "get_or_create_job",
    "index_repository",
    "publish_review",
    "reap_stale_jobs",
    "sync_installation",
]
