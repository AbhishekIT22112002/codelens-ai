"""The six Celery tasks (build contract section 9, ADR-0006, ADR-0007).

A webhook must return in milliseconds; a repository index takes minutes. Everything
expensive therefore happens here, and everything here is written on the assumption that
**the worker will die mid-task**, because at some point it will.

The reliability story, in the order the guarantees stack up:

``acks_late`` + ``reject_on_worker_lost``
    A task killed mid-flight is redelivered rather than silently dropped. That makes
    redelivery normal, which makes idempotency mandatory.
The job row, not the broker
    ``analysis_jobs`` is the durable record. A redelivered task re-reads the row and
    resumes from what is written there, so a crash costs an attempt, not the work.
``JobRepo.claim`` then :class:`~app.workers.locking.JobLock`
    Two guards against concurrent execution, deliberately different. The single-statement
    ``UPDATE`` cannot be won by two workers and survives a Redis outage; the Redis lock is
    fast and stops the wasted clone before it starts. The row claim is taken first so the
    durable guard is the authoritative one; if the Redis lock is then unavailable the
    claim is handed straight back.
Bounded retries
    ``attempt`` is incremented once per execution and compared against ``max_attempts``.
    Exhausting the budget moves the job to ``DEAD_LETTER`` and raises
    :class:`~app.core.errors.PermanentError`, which is outside ``autoretry_for`` and so
    ends the retry chain. There is no path here that retries forever.
Timeouts
    ``soft_time_limit`` raises :class:`SoftTimeLimitExceeded` inside the task, which is
    caught and recorded as a clear timeout on the job. ``time_limit`` is 60s later and
    kills the process; ``reap_stale_jobs`` picks up whatever that leaves behind.

**Metrics.** Queue latency, in-flight count and analysis duration are all recorded by
``JobRepo.transition`` rather than by hand, precisely once per job: the first transition
out of ``QUEUED`` stamps ``started_at``, observes ``QUEUE_LATENCY`` from ``queued_at`` and
increments ``JOBS_IN_FLIGHT``; the transition into a terminal status observes
``ANALYSIS_DURATION`` and releases the gauge. That first transition belongs to *this*
module, not to the orchestrator, so it happens on every execution path -- including the
ones that fail before the orchestrator is ever reached. ``WORKER_FAILURES`` is incremented
here, by task name.

**Dispatch ordering.** :func:`dispatch_job` is never called inside a transaction that has
not committed. Redis is faster than a PostgreSQL commit, so a task dispatched before the
commit can start, fail to find its own job row, and leave a job queued forever.
"""

from __future__ import annotations

import importlib
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final

from celery.exceptions import Ignore, Retry, SoftTimeLimitExceeded

from app.core.celery_app import (
    QUEUE_ANALYSIS,
    QUEUE_DEFAULT,
    QUEUE_INDEXING,
    QUEUE_PUBLISH,
    TASK_ANALYZE_PULL_REQUEST,
    TASK_CLEANUP_CLONES,
    TASK_INDEX_REPOSITORY,
    TASK_PUBLISH_REVIEW,
    TASK_REAP_STALE_JOBS,
    TASK_SYNC_INSTALLATION,
    celery_app,
)
from app.core.config import settings
from app.core.db import session_scope
from app.core.errors import ExternalServiceError, PermanentError, TransientError
from app.core.logging import (
    bind_request_context,
    clear_request_context,
    get_logger,
    get_request_id,
)
from app.core.metrics import WORKER_FAILURES
from app.models.enums import FindingStatus, JobStatus, JobType
from app.repositories.base import redact_error
from app.repositories.job import JobRepo
from app.workers import maintenance
from app.workers.locking import JobLock

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Callable, Sequence

    from celery import Task
    from sqlalchemy.orm import Session

    from app.models.analysis_job import AnalysisJob
    from app.models.finding import Finding
    from app.models.pr_analysis import PRAnalysis
    from app.repositories.finding import FindingRepo
    from app.repositories.installation import InstallationRepo
    from app.repositories.pr_analysis import PRAnalysisRepo
    from app.services.github.checks import CheckRunPublisher
    from app.services.github.review import PublishResult

__all__ = [
    "LOCK_TTL_SECONDS",
    "TASK_DEFAULTS",
    "analyze_pull_request",
    "cleanup_clones",
    "dispatch_job",
    "dispatch_job_id",
    "index_repository",
    "publish_review",
    "reap_stale_jobs",
    "sync_installation",
    "worker_identity",
]

logger = get_logger(__name__)

#: Lock lifetime. Deliberately longer than the hard time limit so the lock can never
#: expire while the task that holds it is still alive -- an expired lock behind a live
#: worker is exactly the double-analysis this module exists to prevent. A worker that is
#: *killed* leaves the lock to time out on its own, and ``reap_stale_jobs`` cleans up the
#: row behind it.
#: How long a claim survives without being renewed.
#:
#: This used to be ``analysis_timeout_seconds + 180`` -- long enough to cover the
#: slowest imaginable analysis, because nothing renewed it. That made the TTL the
#: recovery time after a worker DIES: a segfaulting or OOM-killed child left its job
#: claimed for 33 minutes, no re-dispatch could take it (the claim is rejected), and
#: the reaper correctly reported nothing to reap because the lock had not expired.
#:
#: With ``_lock_heartbeat`` renewing it while the job actually runs, the TTL no longer
#: has to cover the work -- only the gap between two heartbeats. So it is short, and a
#: dead worker's job becomes reclaimable in about two minutes instead of half an hour.
#: A long analysis is unaffected: it keeps renewing for as long as it is alive.
LOCK_TTL_SECONDS: Final[float] = 120.0

#: Renewal interval. A third of the TTL, so two consecutive heartbeats can fail --
#: a Redis blip, a slow database -- before the lock is actually lost.
LOCK_HEARTBEAT_SECONDS: Final[float] = LOCK_TTL_SECONDS / 3.0

#: Shared reliability configuration for every task in this module (contract section 9).
TASK_DEFAULTS: Final[dict[str, Any]] = {
    "bind": True,
    "acks_late": True,
    "reject_on_worker_lost": True,
    "autoretry_for": (TransientError,),
    "retry_backoff": True,
    "retry_backoff_max": 600,
    "retry_jitter": True,
    "max_retries": 3,
    "soft_time_limit": settings.analysis_timeout_seconds,
    "time_limit": settings.analysis_timeout_seconds + 60,
}


# ================================================================== helpers ====


def worker_identity() -> str:
    """Return a stable identity for this worker process.

    Written to ``analysis_jobs.locked_by``, so a stuck job names the process that was
    holding it and ``reap_stale_jobs`` leaves an audit trail an operator can follow back
    to a container.

    Returns:
        ``"<hostname>:<pid>"``.
    """
    return f"{socket.gethostname()}:{os.getpid()}"


def _orchestrator(name: str) -> Callable[[Session, AnalysisJob], Any]:
    """Resolve one orchestrator entry point, importing it only when a task runs.

    The analysis pipeline pulls in tree-sitter, GitPython, Qdrant and the LLM providers.
    Importing that at module scope would make every process that merely *dispatches* a
    task -- the API, ``celery beat`` -- pay for the whole pipeline, and would close an
    import cycle with ``app.services.github.webhook``, which reaches back into
    ``app.workers.idempotency``.

    Args:
        name: Attribute on ``app.services.analysis.orchestrator``.

    Returns:
        The callable, which takes ``(db, job)``.

    Raises:
        PermanentError: When the orchestrator or the entry point is unavailable. Retrying
            cannot fix a missing function, so this is deliberately not transient.
    """
    try:
        module = importlib.import_module("app.services.analysis.orchestrator")
    except ImportError as exc:  # pragma: no cover - deployment/packaging fault
        raise PermanentError(
            f"The analysis orchestrator is not importable: {exc}",
            details={"entry_point": name},
        ) from exc

    runner = getattr(module, name, None)
    if runner is None:  # pragma: no cover - deployment/packaging fault
        raise PermanentError(
            f"app.services.analysis.orchestrator.{name} is not defined.",
            details={"entry_point": name},
        )
    return runner  # type: ignore[no-any-return]


def _skip(job_id: str, status: str, reason: str, **extra: Any) -> dict[str, Any]:
    """Log and shape the return value for a task that declined to do the work."""
    logger.info("task_skipped", job_id=job_id, status=status, reason=reason, **extra)
    return {"job_id": job_id, "status": status, "skipped": reason}


# ------------------------------------------------------------- job execution --


def _run_job(
    task: Task,
    job_id: str,
    *,
    expected_type: JobType,
    runner_name: str,
) -> dict[str, Any]:
    """Execute one ``analysis_jobs`` row end to end, with all the reliability plumbing.

    Shared by :func:`index_repository` and :func:`analyze_pull_request`, which differ only
    in the job type they accept and the orchestrator entry point they call.

    Phases, in order:

    1. **Claim.** Load the row, refuse a terminal or wrong-typed job, take the durable
       ``UPDATE``-based claim, take the Redis lock, increment ``attempt``, and transition
       out of ``QUEUED`` (which is what observes ``QUEUE_LATENCY`` and increments
       ``JOBS_IN_FLIGHT``). Committed before anything expensive begins, so a crash in the
       next phase leaves a claimed, attempted, reapable row rather than a mystery.
    2. **Run.** A *fresh* session for the orchestrator, which owns every stage transition
       from here on and commits when it returns.
    3. **Fail.** Any exception is recorded on the row in its own session -- the run
       session has already been rolled back -- and classified into requeue, fail or
       dead-letter.

    Args:
        task: The bound Celery task, for ``task.request.id`` and ``task.name``.
        job_id: The ``analysis_jobs`` primary key, as a string.
        expected_type: The job type this task is allowed to run.
        runner_name: Entry point on ``app.services.analysis.orchestrator``.

    Returns:
        A small dict describing the outcome, stored as the Celery result.

    Raises:
        SoftTimeLimitExceeded: Re-raised after the job is marked failed.
        PermanentError: When the job was dead-lettered, to stop the retry chain.
        TransientError: Re-raised so Celery's backoff schedules the next attempt.
    """
    request_id = bind_request_context(
        str(getattr(task.request, "id", "") or "") or None,
        task=task.name,
        job_id=str(job_id),
    )
    lock: JobLock | None = None
    started = time.monotonic()

    try:
        with session_scope() as db:
            jobs = JobRepo(db)
            job = jobs.get(job_id)
            if job is None:
                logger.warning("job_row_missing", job_id=str(job_id), task=task.name)
                return {"job_id": str(job_id), "status": "missing"}

            bind_request_context(request_id, repository_id=str(job.repository_id))

            if job.job_type is not expected_type:
                raise PermanentError(
                    f"Job {job_id} is a {job.job_type.value} job and cannot be run by {task.name}.",
                    details={"expected": expected_type.value, "actual": job.job_type.value},
                )

            if bool(job.is_terminal):
                return _skip(str(job_id), job.status.value, "already_terminal")

            worker = worker_identity()
            if not jobs.claim(job, worker, ttl=LOCK_TTL_SECONDS):
                return _skip(str(job_id), job.status.value, "claimed_by_another_worker")

            # Redis lock second: the row claim is the durable guard, this one only saves
            # the wasted clone. A degraded (no-op) lock still returns True by design.
            lock = JobLock.for_analysis(job.repository_id, job.commit_sha, ttl=LOCK_TTL_SECONDS)
            if not lock.acquire():
                jobs.release(job)
                lock = None
                return _skip(str(job_id), job.status.value, "locked_by_another_worker")

            jobs.increment_attempt(job, celery_task_id=request_id)
            if int(job.attempt or 0) > int(job.max_attempts or 0):
                jobs.transition(
                    job,
                    JobStatus.DEAD_LETTER,
                    stage="dead_letter",
                    error=(
                        f"Redelivered after the retry budget was spent "
                        f"({job.attempt}/{job.max_attempts} attempts)."
                    ),
                    error_type="RetryBudgetExhausted",
                    locked_by=None,
                    locked_at=None,
                    lock_expires_at=None,
                )
                return _skip(str(job_id), JobStatus.DEAD_LETTER.value, "attempts_exhausted")

            attempt = int(job.attempt or 0)
            max_attempts = int(job.max_attempts or 0)
            # The first move out of QUEUED: this is what records queue latency and the
            # in-flight gauge, exactly once per job.
            jobs.transition(job, JobStatus.CLONING, stage="worker_started", progress=1)
            logger.info(
                "task_started",
                job_id=str(job_id),
                job_type=expected_type.value,
                attempt=attempt,
                max_attempts=max_attempts,
                worker=worker,
                lock_degraded=lock.degraded,
            )

        runner = _orchestrator(runner_name)
        # The heartbeat spans the whole run: the claim is renewed for as long as this
        # worker is alive, and stops the moment it is not.
        with _lock_heartbeat(job_id, lock), session_scope() as db:
            job = JobRepo(db).get_or_404(job_id)
            runner(db, job)
            final_status = job.status.value

        elapsed = time.monotonic() - started
        logger.info(
            "task_completed",
            job_id=str(job_id),
            job_type=expected_type.value,
            status=final_status,
            attempt=attempt,
            duration_seconds=round(elapsed, 3),
        )
        return {
            "job_id": str(job_id),
            "status": final_status,
            "attempt": attempt,
            "duration_seconds": round(elapsed, 3),
        }

    except SoftTimeLimitExceeded as exc:
        WORKER_FAILURES.labels(task=task.name).inc()
        outcome = _record_failure(str(job_id), exc, timeout=True)
        logger.error(
            "task_timed_out",
            job_id=str(job_id),
            job_type=expected_type.value,
            outcome=outcome,
            soft_time_limit=settings.analysis_timeout_seconds,
        )
        raise
    except (Retry, Ignore):
        raise
    except Exception as exc:
        WORKER_FAILURES.labels(task=task.name).inc()
        outcome = _record_failure(str(job_id), exc)
        logger.error(
            "task_failed",
            job_id=str(job_id),
            job_type=expected_type.value,
            outcome=outcome,
            error_type=type(exc).__name__,
            error=redact_error(exc),
            exc_info=True,
        )
        if outcome == JobStatus.DEAD_LETTER.value:
            # Outside ``autoretry_for``: this is what ends the retry chain for good.
            raise PermanentError(
                f"Job {job_id} exhausted its retry budget and was dead-lettered.",
                details={"job_id": str(job_id)},
            ) from exc
        raise
    finally:
        if lock is not None:
            lock.release()
        clear_request_context()


@contextmanager
def _lock_heartbeat(
    job_id: uuid.UUID | str,
    lock: JobLock | None,
) -> Iterator[None]:
    """Keep a running job's claim alive, on both the row and the Redis lock.

    The two expire together by design (see ``workers.locking``), so both are renewed
    here. A failure to renew is logged and retried on the next beat rather than raised:
    losing the lock is recoverable -- the reaper requeues the job -- while killing a
    healthy analysis over one slow Redis call is not.

    The thread is a daemon and is joined on exit, so it cannot outlive the task and
    keep refreshing a lock nobody holds.
    """
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(LOCK_HEARTBEAT_SECONDS):
            try:
                with session_scope() as db:
                    jobs = JobRepo(db)
                    job = jobs.get(job_id)
                    # Gone or finished: nothing left to hold.
                    if job is None or bool(job.is_terminal):
                        return
                    jobs.extend_lock(job, ttl=LOCK_TTL_SECONDS)
                if lock is not None:
                    lock.extend()
            except Exception as exc:  # noqa: BLE001 - a failed beat must not kill the job
                logger.warning(
                    "lock_heartbeat_failed",
                    job_id=str(job_id),
                    error=redact_error(exc),
                )

    thread = threading.Thread(target=beat, name=f"job-heartbeat-{str(job_id)[:8]}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)


def _record_failure(job_id: str, exc: BaseException, *, timeout: bool = False) -> str:
    """Write a failed attempt onto the job row and decide what happens next.

    Runs in its own session: the session the failure happened in has already been rolled
    back by :func:`~app.core.db.session_scope`, so writing the failure there would be
    discarded -- which is how a job silently stays ``PARSING`` forever.

    The classification is deliberately narrow:

    * **Timeout** -> ``FAILED``. A soft time limit means the analysis is too big or the
      pipeline is wedged; blindly retrying spends another 15 minutes to learn the same
      thing. An operator (or ``POST /jobs/{id}/retry``) can restart it.
    * **Transient, budget remaining** -> back to ``QUEUED``, lock released, ``queued_at``
      restamped so the retry's wait is measured honestly. Celery's backoff schedules it.
    * **Transient, budget spent** -> ``DEAD_LETTER``.
    * **Anything else** -> ``FAILED``. It is not in ``autoretry_for``, so there is no
      retry to schedule, and ``get_or_create_job`` can reset it when a human asks.

    Args:
        job_id: The job that failed.
        exc: The exception. Redacted by ``JobRepo.transition`` before it is stored, so a
            tokenised clone URL never reaches the dashboard.
        timeout: Whether this was a soft time limit rather than an error.

    Returns:
        The resulting status value, or ``"missing"`` / the existing terminal status when
        there was nothing to update.
    """
    try:
        with session_scope() as db:
            jobs = JobRepo(db)
            job = jobs.get(job_id)
            if job is None:
                return "missing"
            if bool(job.is_terminal):
                return job.status.value

            job.locked_by = None
            job.locked_at = None
            job.lock_expires_at = None

            if timeout:
                jobs.transition(
                    job,
                    JobStatus.FAILED,
                    stage="timeout",
                    error=(
                        f"Analysis exceeded its {settings.analysis_timeout_seconds}s time "
                        f"limit during stage '{job.stage or job.status.value}'."
                    ),
                    error_type="SoftTimeLimitExceeded",
                )
                return JobStatus.FAILED.value

            attempt = int(job.attempt or 0)
            budget = int(job.max_attempts or 0)
            if isinstance(exc, TransientError) and attempt < budget:
                maintenance.release_in_flight(job)
                jobs.transition(
                    job,
                    JobStatus.QUEUED,
                    stage="retry_scheduled",
                    progress=0,
                    error=exc,
                    started_at=None,
                    completed_at=None,
                    duration_ms=None,
                )
                return JobStatus.QUEUED.value

            status = JobStatus.DEAD_LETTER if attempt >= budget else JobStatus.FAILED
            jobs.transition(job, status, stage=status.value, error=exc)
            return status.value
    except Exception as bookkeeping_error:  # pragma: no cover - database is also down
        logger.error(
            "job_failure_not_recorded",
            job_id=str(job_id),
            error=str(bookkeeping_error),
        )
        return "unrecorded"


# ================================================================ dispatch ====


def dispatch_job_id(
    job_id: uuid.UUID | str,
    job_type: JobType | str,
    *,
    countdown: float | None = None,
) -> str | None:
    """Enqueue the task that runs one job, by id and type.

    **Call this after committing**, never before: see the module docstring.

    Args:
        job_id: The ``analysis_jobs`` primary key.
        job_type: Which pipeline to run.
        countdown: Optional delay in seconds.

    Returns:
        The Celery task id, or ``None`` when the job type has no task (which is logged
        rather than raised -- a dispatch failure must not lose the job row, and the
        reaper will find it).
    """
    try:
        resolved = JobType(job_type)
    except ValueError:
        logger.error("job_dispatch_unknown_type", job_id=str(job_id), job_type=str(job_type))
        return None

    task = {
        JobType.REPOSITORY_INDEX: index_repository,
        JobType.PULL_REQUEST_ANALYSIS: analyze_pull_request,
    }[resolved]

    options: dict[str, Any] = {}
    if countdown is not None:
        options["countdown"] = max(float(countdown), 0.0)

    async_result = task.apply_async(args=[str(job_id)], **options)
    logger.info(
        "job_dispatched",
        job_id=str(job_id),
        job_type=resolved.value,
        celery_task_id=async_result.id,
    )
    return str(async_result.id)


def dispatch_job(job: AnalysisJob, *, countdown: float | None = None) -> str | None:
    """Enqueue the task that runs ``job``.

    **Call this after committing**, never before: see the module docstring.

    Args:
        job: The queued job.
        countdown: Optional delay in seconds.

    Returns:
        The Celery task id, or ``None`` when nothing could be dispatched.
    """
    return dispatch_job_id(job.id, job.job_type, countdown=countdown)


# =================================================================== tasks ====


@celery_app.task(name=TASK_INDEX_REPOSITORY, queue=QUEUE_INDEXING, **TASK_DEFAULTS)
def index_repository(self: Task, job_id: str) -> dict[str, Any]:
    """Build (or refresh) a repository's symbol index and dependency graph.

    Queue ``indexing``, kept separate from ``analysis`` so a slow first-time index of a
    large repository never starves the pull-request reviews people are waiting on.

    Args:
        job_id: A ``repository_index`` job id.

    Returns:
        ``{"job_id", "status", "attempt", "duration_seconds"}``.
    """
    return _run_job(
        self,
        job_id,
        expected_type=JobType.REPOSITORY_INDEX,
        runner_name="run_repository_index",
    )


@celery_app.task(name=TASK_ANALYZE_PULL_REQUEST, queue=QUEUE_ANALYSIS, **TASK_DEFAULTS)
def analyze_pull_request(self: Task, job_id: str) -> dict[str, Any]:
    """Run the full pull-request pipeline: diff, impact, risk, findings, publication.

    Args:
        job_id: A ``pull_request_analysis`` job id.

    Returns:
        ``{"job_id", "status", "attempt", "duration_seconds"}``.
    """
    return _run_job(
        self,
        job_id,
        expected_type=JobType.PULL_REQUEST_ANALYSIS,
        runner_name="run_pull_request_analysis",
    )


@celery_app.task(name=TASK_PUBLISH_REVIEW, queue=QUEUE_PUBLISH, **TASK_DEFAULTS)
def publish_review(self: Task, pr_analysis_id: str) -> dict[str, Any]:
    """Post one analysis' review and check run back to GitHub.

    Separate from :func:`analyze_pull_request`, on its own queue, for one reason: the
    analysis is already persisted by the time this runs. A GitHub outage should cost a
    retry of the *publication*, not a re-run of the whole pipeline, and a backed-up
    ``publish`` queue must not block analyses from finishing.

    Findings are marked ``PUBLISHED`` only after GitHub accepts them, and the review
    carries a hidden dedupe marker per finding, so a redelivered publish recognises what
    it already posted and does not comment twice (ADR-0009).

    Args:
        pr_analysis_id: The ``pr_analyses`` primary key.

    Returns:
        ``{"pr_analysis_id", "status", "posted", "demoted", "skipped", "errors"}``.

    Raises:
        TransientError: When nothing reached GitHub and the failure looks retryable, so
            the backoff schedule gets another go at it.
    """
    bind_request_context(
        str(getattr(self.request, "id", "") or "") or None,
        task=self.name,
        pr_analysis_id=str(pr_analysis_id),
    )
    try:
        return _publish_review(str(pr_analysis_id))
    except (Retry, Ignore):
        raise
    except Exception as exc:
        WORKER_FAILURES.labels(task=self.name).inc()
        logger.error(
            "publish_review_failed",
            pr_analysis_id=str(pr_analysis_id),
            error_type=type(exc).__name__,
            error=redact_error(exc),
            exc_info=True,
        )
        raise
    finally:
        clear_request_context()


def _publish_review(pr_analysis_id: str) -> dict[str, Any]:
    """Load the analysis, publish it, and persist what GitHub accepted.

    The session is held across the GitHub calls on purpose. The publishers read ORM state
    while they render (severity, dedupe key, file path, the repository's owner/name), so
    detaching the objects first would only trade a held session for a lazy-load crash --
    and unlike the analysis pipeline this task is a handful of HTTP calls, not minutes of
    CPU.
    """
    from app.repositories.finding import FindingRepo
    from app.repositories.pr_analysis import PRAnalysisRepo
    from app.services.github.app_auth import get_app_auth
    from app.services.github.checks import CheckRunPublisher
    from app.services.github.review import ReviewPublisher

    with session_scope() as db:
        analyses = PRAnalysisRepo(db)
        analysis = analyses.get(pr_analysis_id)
        if analysis is None:
            logger.warning("pr_analysis_missing", pr_analysis_id=str(pr_analysis_id))
            return {"pr_analysis_id": str(pr_analysis_id), "status": "missing"}

        repository = analysis.repository
        pull_request = analysis.pull_request
        bind_request_context(get_request_id(), repository_id=str(analysis.repository_id))

        installation = repository.installation
        auth = get_app_auth()
        if installation is None or installation.deleted_at is not None or not auth.is_configured():
            # Contract section 15: without App credentials the product still analyses,
            # it just cannot talk back to GitHub. That is a supported mode, not an error.
            logger.info(
                "publish_skipped_github_not_configured",
                pr_analysis_id=str(pr_analysis_id),
                repository=repository.full_name,
                has_installation=installation is not None,
                app_configured=auth.is_configured(),
            )
            return {"pr_analysis_id": str(pr_analysis_id), "status": "github_not_configured"}

        findings_repo = FindingRepo(db)
        findings = findings_repo.for_analysis(analysis.id, status=FindingStatus.PENDING)

        with auth.installation_client(installation.installation_id) as client:
            result = ReviewPublisher(client, repository).publish(pull_request, analysis, findings)
            check_error = _complete_check_run(
                CheckRunPublisher(client, repository), analysis, findings
            )

        if check_error:
            result.errors.append(check_error)

        published = _persist_publication(findings_repo, analyses, analysis, findings, result)

        logger.info(
            "publish_review_complete",
            pr_analysis_id=str(pr_analysis_id),
            repository=repository.full_name,
            number=pull_request.number,
            posted=result.posted,
            demoted=result.demoted,
            skipped=result.skipped,
            published=published,
            errors=len(result.errors),
        )

        if not result.published and result.errors:
            raise TransientError(
                "Nothing reached GitHub; the review will be retried.",
                details={"pr_analysis_id": str(pr_analysis_id), "errors": result.errors[:3]},
            )

        return {
            "pr_analysis_id": str(pr_analysis_id),
            "status": "published" if result.published else "nothing_to_publish",
            "posted": result.posted,
            "demoted": result.demoted,
            "skipped": result.skipped,
            "published_findings": published,
            "errors": result.errors,
        }


def _complete_check_run(
    publisher: CheckRunPublisher,
    analysis: PRAnalysis,
    findings: Sequence[Finding],
) -> str | None:
    """Finish the check run, if the analysis started one.

    A failed check-run update is reported, not raised: the review is the product surface
    that matters and it has already been posted by the time this runs.
    """
    check_run_id = analysis.check_run_id
    if not check_run_id:
        return None
    try:
        publisher.complete(int(check_run_id), analysis, findings)
    except ExternalServiceError as exc:
        logger.warning("check_run_complete_failed", check_run_id=int(check_run_id), error=str(exc))
        return f"check run: {exc}"
    return None


def _persist_publication(
    findings_repo: FindingRepo,
    analyses: PRAnalysisRepo,
    analysis: PRAnalysis,
    findings: Sequence[Finding],
    result: PublishResult,
) -> int:
    """Mark findings published and roll the count onto the analysis row.

    Every finding handed to the publisher reached GitHub one way or another -- inline,
    demoted into the summary body, or recognised as already posted by a previous run -- so
    all of them move to ``PUBLISHED``. Only the inline ones have a comment id.
    """
    if not result.published:
        return 0

    comment_ids: dict[str, int] = dict(result.comment_ids or {})
    published = 0
    for finding in findings:
        key = str(finding.dedupe_key or "").lower()
        findings_repo.mark_published(finding, comment_ids.get(key))
        published += 1

    if published:
        analyses.update(
            analysis,
            published_findings_count=int(analysis.published_findings_count or 0) + published,
        )
    return published


@celery_app.task(name=TASK_SYNC_INSTALLATION, queue=QUEUE_DEFAULT, **TASK_DEFAULTS)
def sync_installation(self: Task, installation_id: str) -> dict[str, Any]:
    """Reconcile one GitHub App installation's repository list with ours.

    Installation webhooks describe repositories sparsely -- an id, a name, a private flag
    -- so the payload handler records what it can and leaves the full refresh to this
    task, which reads the installation's repositories from the API.

    Args:
        installation_id: GitHub's **numeric** installation id (what the webhook carries),
            or our own ``github_installations`` UUID. Both are accepted because the two
            call sites naturally hold different ones.

    Returns:
        ``{"installation_id", "status", "repositories"}``.
    """
    bind_request_context(
        str(getattr(self.request, "id", "") or "") or None,
        task=self.name,
        installation_id=str(installation_id),
    )
    try:
        return _sync_installation(str(installation_id))
    except (Retry, Ignore):
        raise
    except Exception as exc:
        WORKER_FAILURES.labels(task=self.name).inc()
        logger.error(
            "installation_sync_failed",
            installation_id=str(installation_id),
            error_type=type(exc).__name__,
            error=redact_error(exc),
            exc_info=True,
        )
        raise
    finally:
        clear_request_context()


def _sync_installation(installation_id: str) -> dict[str, Any]:
    """Resolve the installation by either id shape and run the reconciliation."""
    from app.repositories.installation import InstallationRepo
    from app.services.github.installation_sync import sync_installation_repositories

    with session_scope() as db:
        installations = InstallationRepo(db)
        installation = _resolve_installation(installations, installation_id)
        if installation is None:
            logger.warning("installation_not_found", installation_id=str(installation_id))
            return {"installation_id": str(installation_id), "status": "missing"}

        repositories = sync_installation_repositories(db, installation)
        logger.info(
            "installation_synced",
            installation_id=installation.installation_id,
            organization_id=str(installation.organization_id),
            repositories=len(repositories),
        )
        return {
            "installation_id": str(installation.installation_id),
            "status": "synced",
            "repositories": len(repositories),
        }


def _resolve_installation(installations: InstallationRepo, value: str) -> Any:
    """Look an installation up by GitHub's numeric id, falling back to our UUID."""
    text = str(value).strip()
    try:
        return installations.get_by_installation_id(int(text))
    except (TypeError, ValueError):
        pass
    try:
        return installations.get(uuid.UUID(text))
    except (TypeError, ValueError):
        return None


@celery_app.task(name=TASK_REAP_STALE_JOBS, queue=QUEUE_DEFAULT, **TASK_DEFAULTS)
def reap_stale_jobs(self: Task) -> dict[str, Any]:
    """Beat task (every 60s): recover jobs whose worker died holding them.

    Redis is not a durable broker (ADR-0006). This is the sweep that makes that
    acceptable: anything past its lock expiry, or simply untouched past the cutoff, is
    requeued if it still has attempts and dead-lettered if it does not.

    Re-dispatch happens **after** the commit, because a task that starts before the row is
    durable will not find it.

    Returns:
        ``{"scanned", "requeued", "dead_lettered", "dispatched", "dispatch_failures"}``.
    """
    bind_request_context(str(getattr(self.request, "id", "") or "") or None, task=self.name)
    try:
        with session_scope() as db:
            stats = maintenance.reap_stale_jobs(db)
        redispatch: list[tuple[str, str]] = list(stats.pop("redispatch", []))

        dispatched = 0
        failures = 0
        for job_id, job_type in redispatch:
            if dispatch_job_id(job_id, job_type) is None:
                failures += 1
            else:
                dispatched += 1

        stats["dispatched"] = dispatched
        stats["dispatch_failures"] = failures
        if stats["scanned"]:
            logger.info("reap_stale_jobs_complete", **stats)
        return stats
    except (Retry, Ignore):
        raise
    except Exception as exc:
        WORKER_FAILURES.labels(task=self.name).inc()
        logger.error("reap_stale_jobs_failed", error=redact_error(exc), exc_info=True)
        raise
    finally:
        clear_request_context()


@celery_app.task(name=TASK_CLEANUP_CLONES, queue=QUEUE_DEFAULT, **TASK_DEFAULTS)
def cleanup_clones(self: Task) -> dict[str, Any]:
    """Beat task (hourly): reclaim disk from stale clones and superseded snapshots.

    Both sweeps live here because they are the same job -- keeping the storage a crashed
    analysis leaves behind from accumulating -- and because two hourly beats for one
    concern is one beat too many. Snapshot pruning is best-effort: a failure there is
    logged and the clone sweep still counts.

    Returns:
        ``{"clones": {...}, "versions": {...}}`` -- the two stats dicts, as returned by
        ``app.workers.maintenance``.
    """
    bind_request_context(str(getattr(self.request, "id", "") or "") or None, task=self.name)
    try:
        clones = maintenance.cleanup_clones()

        versions: dict[str, Any]
        try:
            with session_scope() as db:
                versions = maintenance.prune_old_versions(db)
        except Exception as exc:
            versions = {"error": str(redact_error(exc) or "")}
            logger.warning("prune_old_versions_failed", error=redact_error(exc))

        logger.info("cleanup_complete", clones=clones, versions=versions)
        return {"clones": clones, "versions": versions}
    except (Retry, Ignore):
        raise
    except Exception as exc:
        WORKER_FAILURES.labels(task=self.name).inc()
        logger.error("cleanup_clones_failed", error=redact_error(exc), exc_info=True)
        raise
    finally:
        clear_request_context()
