"""Data access for :class:`~app.models.analysis_job.AnalysisJob`.

The job **row**, not the Celery task, is the source of truth for job state: a
worker that dies mid-flight loses its lock, not its progress, and the SSE
endpoint can stream status without ever talking to the broker.

Two mechanisms deserve their own attention:

* :meth:`JobRepo.transition` maintains the ``stages`` JSONB timeline -- an
  append-only list of ``{stage, status, started_at, finished_at, progress}``
  records.  It is what turns "the job is running" into the stage-by-stage
  progress bar the UI shows, and it is also where the queue-latency and
  analysis-duration Prometheus metrics are observed, so no worker has to
  remember to record them.
* :meth:`JobRepo.claim` is an optimistic single-statement ``UPDATE`` that two
  workers cannot both win.  It complements the Redis ``JobLock``: Redis stops
  the duplicate work, the row makes the lock recoverable after a crash.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Select, or_, select, update

from app.core.errors import AnalysisError
from app.core.logging import get_logger
from app.core.metrics import ANALYSIS_DURATION, JOBS_IN_FLIGHT, QUEUE_LATENCY
from app.core.pagination import DEFAULT_PAGE, DEFAULT_PAGE_SIZE
from app.models.analysis_job import TERMINAL_JOB_STATUSES, AnalysisJob
from app.models.enums import JobStatus, JobType
from app.models.repository import Repository
from app.repositories.base import BaseRepo, redact_error

__all__ = ["DEFAULT_LOCK_TTL_SECONDS", "JobRepo"]

logger = get_logger(__name__)

#: Default lifetime of a job lock, in seconds.  Long enough to survive a slow
#: clone, short enough that a crashed worker's job is requeued promptly.
DEFAULT_LOCK_TTL_SECONDS = 900

#: Statuses that mean "queued but not yet picked up".
_PRE_START_STATUSES = frozenset({JobStatus.QUEUED})


class JobRepo(BaseRepo[AnalysisJob]):
    """Data access for background analysis jobs."""

    model = AnalysisJob

    # ------------------------------------------------------------------ reads --

    def get_by_idempotency_key(self, key: str) -> AnalysisJob | None:
        """Fetch a job by its idempotency key.

        The key is the sha256 of ``(job_type, repository_id, sha, base_sha)``
        (ADR-0007), so this is the lookup that collapses duplicate webhook
        deliveries -- and a user hammering "Analyze" -- onto one job.

        Args:
            key: The idempotency key.

        Returns:
            The job, or ``None``.

        """
        normalized = str(key or "").strip()
        if not normalized:
            return None
        stmt = select(AnalysisJob).where(AnalysisJob.idempotency_key == normalized).limit(1)
        return self.db.execute(stmt).scalars().first()

    def get_for_org(
        self,
        job_id: uuid.UUID,
        organization_id: uuid.UUID,
    ) -> AnalysisJob | None:
        """Fetch one job, scoped to its tenant.

        Args:
            job_id: The job id from the request.
            organization_id: The caller's organization.

        Returns:
            The job, or ``None`` when it does not exist or belongs to another
            organization (ADR-0014).

        """
        stmt = (
            select(AnalysisJob)
            .join(Repository, Repository.id == AnalysisJob.repository_id)
            .where(
                AnalysisJob.id == job_id,
                Repository.organization_id == organization_id,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def for_repository(self, repository_id: uuid.UUID) -> Select[tuple[AnalysisJob]]:
        """Return ``select(AnalysisJob)`` filtered to one repository, newest first.

        Args:
            repository_id: The repository to scope to.

        Returns:
            A scoped statement.

        """
        return (
            select(AnalysisJob)
            .where(AnalysisJob.repository_id == repository_id)
            .order_by(AnalysisJob.created_at.desc())
        )

    def recent_for_repository(
        self,
        repository_id: uuid.UUID,
        *,
        status: JobStatus | str | None = None,
        job_type: JobType | str | None = None,
        page: int = DEFAULT_PAGE,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[list[AnalysisJob], int]:
        """Return one page of a repository's jobs, newest first.

        Args:
            repository_id: The repository to list.
            status: Optional status filter.
            job_type: Optional job-type filter.
            page: 1-based page number.
            page_size: Rows per page.

        Returns:
            ``(rows, total)``.

        """
        stmt = self.for_repository(repository_id)
        if status is not None:
            stmt = stmt.where(AnalysisJob.status == JobStatus(status))
        if job_type is not None:
            stmt = stmt.where(AnalysisJob.job_type == JobType(job_type))
        return self.paginate(stmt, page, page_size)

    def stale(
        self,
        older_than: datetime | timedelta,
        *,
        limit: int = 100,
    ) -> list[AnalysisJob]:
        """Return non-terminal jobs that appear to have been abandoned.

        A job is stale when its lock has expired (its worker died holding it) or
        when it has simply not been touched since the cutoff (its worker was
        killed before it ever claimed the row).  ``codelens.reap_stale_jobs``
        runs this every 60 seconds and requeues or dead-letters what it finds.

        Args:
            older_than: A cutoff timestamp, or an age expressed as a
                :class:`~datetime.timedelta` measured back from now.
            limit: Maximum rows, so one reaper pass stays bounded.

        Returns:
            The stale jobs, least recently updated first.

        """
        now = datetime.now(tz=UTC)
        cutoff = now - older_than if isinstance(older_than, timedelta) else older_than
        stmt = (
            select(AnalysisJob)
            .where(
                AnalysisJob.status.notin_(_terminal_statuses()),
                or_(
                    AnalysisJob.lock_expires_at < now,
                    AnalysisJob.updated_at < cutoff,
                ),
            )
            .order_by(AnalysisJob.updated_at.asc())
            .limit(max(int(limit), 1))
        )
        return list(self.db.execute(stmt).scalars().all())

    # ----------------------------------------------------------------- writes --

    def create_job(
        self,
        *,
        repository_id: uuid.UUID,
        job_type: JobType | str,
        commit_sha: str,
        idempotency_key: str,
        base_sha: str | None = None,
        pull_request_id: uuid.UUID | None = None,
        repository_version_id: uuid.UUID | None = None,
        max_attempts: int = 3,
        celery_task_id: str | None = None,
    ) -> AnalysisJob:
        """Create a queued job.

        ``queued_at`` is stamped here rather than by the worker, because it is
        the start of the interval the ``QUEUE_LATENCY`` histogram measures.

        Args:
            repository_id: Repository the job operates on.
            job_type: ``repository_index`` or ``pull_request_analysis``.
            commit_sha: Head commit the job will work at.
            idempotency_key: Key from
                ``app.workers.idempotency.build_idempotency_key``.
            base_sha: Baseline commit, for a pull-request analysis.
            pull_request_id: The pull request, when analysing one.
            repository_version_id: The snapshot, when one already exists.
            max_attempts: Retry budget before the job is dead-lettered.
            celery_task_id: Broker task id, when already known.

        Returns:
            The queued job, flushed.

        """
        now = datetime.now(tz=UTC)
        return self.create(
            repository_id=repository_id,
            pull_request_id=pull_request_id,
            repository_version_id=repository_version_id,
            job_type=JobType(job_type),
            status=JobStatus.QUEUED,
            idempotency_key=str(idempotency_key),
            commit_sha=str(commit_sha),
            base_sha=(str(base_sha) if base_sha else None),
            max_attempts=int(max_attempts),
            celery_task_id=celery_task_id,
            queued_at=now,
            stage=JobStatus.QUEUED.value,
            # Seed the timeline with the queued entry, so the UI can show the
            # wait for a worker as a stage of its own rather than as a gap
            # before the first thing that happened.
            stages=[
                {
                    "stage": JobStatus.QUEUED.value,
                    "status": JobStatus.QUEUED.value,
                    "started_at": now.isoformat(),
                    "finished_at": None,
                    "progress": 0,
                }
            ],
        )

    def transition(
        self,
        job: AnalysisJob,
        status: JobStatus | str,
        *,
        stage: str | None = None,
        progress: int | None = None,
        error: Any = None,
        **fields: Any,
    ) -> AnalysisJob:
        """Move a job to a new status and append to its stage timeline.

        Every state change in the orchestrator goes through here, which buys
        three things for free:

        * **A timeline.** The previous ``stages`` entry is closed with a UTC
          ``finished_at`` and a new ``{stage, status, started_at, progress}``
          record is appended, so the SSE stream and the UI can show how long each
          phase took rather than just a spinner.  The list is *rebound*, not
          mutated, because a plain ``list`` in a JSONB column is not
          change-tracked by the unit of work -- mutating it in place would
          silently lose the update.
        * **Queue latency.** The first move out of ``QUEUED`` stamps
          ``started_at`` and observes ``QUEUE_LATENCY`` from ``queued_at``.
        * **Analysis duration.** A move into a terminal status stamps
          ``completed_at``/``duration_ms``, observes ``ANALYSIS_DURATION``
          labelled by job type and outcome, and releases the in-flight gauge.

        Args:
            job: The job to move.
            status: The new status.
            stage: Human-readable stage name; defaults to the status value.
            progress: Percentage 0-100; forced to 100 on completion.
            error: Exception or message, redacted before it is stored.
            **fields: Any other columns to set (``celery_task_id``,
                ``repository_version_id``, ``attempt``, ...).

        Returns:
            The updated job.

        """
        # Terminal means terminal.
        #
        # POST /jobs/{id}/cancel marks the row cancelled and asks Celery to revoke, but a
        # worker already inside the analysis is deliberately not killed -- SIGTERM to a
        # prefork child mid-transaction is how an index gets half-written. So the worker
        # keeps running, and without this it would finish, transition to COMPLETED and
        # overwrite the cancellation: the user pressed Stop, refreshed, and found a
        # completed analysis with a score.
        #
        # Every stage boundary goes through transition(), which makes this the one place
        # that turns "cancelled" into "and therefore stop":
        #
        #   * a move to a NON-terminal status raises, so the next stage boundary after
        #     the cancel unwinds the task through its normal error path and the finally
        #     block releases the lock;
        #   * a move to another TERMINAL status is a silent no-op, because _record_failure
        #     runs on the way out and would otherwise rewrite CANCELLED as FAILED.
        #
        # It also protects the ordinary races -- a duplicate delivery finishing a job
        # that already failed, a reaper and a worker both deciding at once.
        requested = status if isinstance(status, JobStatus) else JobStatus(str(status))

        # Read the status back from the DATABASE, not from `job`.
        #
        # The cancel is written by the API in its own session and committed. The worker
        # loaded this job at the start of the task and its identity-map copy still says
        # `parsing`, so checking job.status here sees the stale value and the analysis
        # runs to completion regardless -- which is exactly what happened the first time
        # this guard was written.
        #
        # A column query rather than session.refresh(): refresh would discard whatever
        # the caller has already set on the instance, and under READ COMMITTED a fresh
        # statement sees the other transaction's commit, which is all this needs.
        live_status = self.db.execute(
            select(AnalysisJob.status).where(AnalysisJob.id == job.id)
        ).scalar_one_or_none()
        current = live_status if live_status is not None else job.status

        if current in TERMINAL_JOB_STATUSES:
            if requested in TERMINAL_JOB_STATUSES:
                logger.info(
                    "job_transition_ignored",
                    job_id=str(job.id),
                    current=current.value,
                    requested=requested.value,
                    reason="already_terminal",
                )
                return job
            raise AnalysisError(
                f"Job {job.id} is {current.value} and will not be resumed.",
                details={
                    "job_id": str(job.id),
                    "status": current.value,
                    "stage": stage,
                },
            )

        new_status = JobStatus(status)
        now = datetime.now(tz=UTC)
        values: dict[str, Any] = dict(fields)
        stage_name = stage or new_status.value

        if error is not None:
            values["error"] = redact_error(error)
            if isinstance(error, BaseException):
                values.setdefault("error_type", type(error).__name__)

        if progress is not None:
            values["progress"] = max(0, min(int(progress), 100))

        starting = (
            job.started_at is None
            and new_status not in _PRE_START_STATUSES
            and new_status not in TERMINAL_JOB_STATUSES
        )
        if starting:
            values["started_at"] = now
            if job.queued_at is not None:
                QUEUE_LATENCY.observe(max((now - job.queued_at).total_seconds(), 0.0))
            JOBS_IN_FLIGHT.inc()

        finishing = new_status in TERMINAL_JOB_STATUSES and job.completed_at is None
        if finishing:
            values["completed_at"] = now
            started = job.started_at or job.queued_at or job.created_at
            elapsed = max((now - started).total_seconds(), 0.0) if started else 0.0
            values.setdefault("duration_ms", int(elapsed * 1000))
            if new_status is JobStatus.COMPLETED:
                values.setdefault("progress", 100)
            ANALYSIS_DURATION.labels(
                job_type=job.job_type.value,
                status=new_status.value,
            ).observe(elapsed)
            if job.started_at is not None:
                JOBS_IN_FLIGHT.dec()

        values["stages"] = self._append_stage(
            job,
            stage=stage_name,
            status=new_status,
            at=now,
            progress=values.get("progress", job.progress),
            error=values.get("error"),
        )
        values["stage"] = stage_name

        updated = self.update(job, status=new_status, **values)
        logger.info(
            "job_transitioned",
            job_id=str(updated.id),
            repository_id=str(updated.repository_id),
            status=new_status.value,
            stage=stage_name,
            progress=updated.progress,
        )
        return updated

    @staticmethod
    def _append_stage(
        job: AnalysisJob,
        *,
        stage: str,
        status: JobStatus,
        at: datetime,
        progress: int | None,
        error: str | None,
    ) -> list[Any]:
        """Return a new ``stages`` list with the previous entry closed and one added."""
        timeline = [
            dict(entry) if isinstance(entry, dict) else entry for entry in (job.stages or [])
        ]
        if timeline and isinstance(timeline[-1], dict) and not timeline[-1].get("finished_at"):
            timeline[-1]["finished_at"] = at.isoformat()

        entry: dict[str, Any] = {
            "stage": stage,
            "status": status.value,
            "started_at": at.isoformat(),
            "finished_at": None,
            "progress": int(progress or 0),
        }
        if error:
            entry["error"] = error
        if status in TERMINAL_JOB_STATUSES:
            entry["finished_at"] = at.isoformat()
        timeline.append(entry)
        return timeline

    def claim(
        self,
        job: AnalysisJob,
        worker_id: str,
        ttl: int | float | timedelta = DEFAULT_LOCK_TTL_SECONDS,
    ) -> bool:
        """Try to take exclusive ownership of a job.

        One statement, no read-then-write race::

            UPDATE analysis_jobs
               SET locked_by = :worker, locked_at = :now, lock_expires_at = :expiry
             WHERE id = :job_id
               AND status NOT IN (<terminal statuses>)
               AND (locked_by IS NULL OR lock_expires_at < :now)

        Whichever worker's ``UPDATE`` commits first reports ``rowcount == 1``;
        every other worker sees ``0`` and backs off.  An *expired* lock is
        treated as free, which is what lets ``codelens.reap_stale_jobs`` hand a
        crashed worker's job to somebody else without any manual intervention.

        Args:
            job: The job to claim.
            worker_id: Stable identity of the claiming worker (hostname + pid).
            ttl: Lock lifetime, as seconds or a :class:`~datetime.timedelta`.

        Returns:
            ``True`` when this caller now owns the job.

        """
        now = datetime.now(tz=UTC)
        lifetime = ttl if isinstance(ttl, timedelta) else timedelta(seconds=float(ttl))
        expires_at = now + lifetime

        self.db.flush()
        # SQLAlchemy types `Session.execute` as `Result[Any]`, but `rowcount` lives on
        # `CursorResult`, which is what a DML statement actually returns at runtime.
        result = cast(
            "CursorResult[Any]",
            self.db.execute(
                update(AnalysisJob)
                .where(
                    AnalysisJob.id == job.id,
                    AnalysisJob.status.notin_(_terminal_statuses()),
                    or_(
                        AnalysisJob.locked_by.is_(None),
                        AnalysisJob.lock_expires_at < now,
                    ),
                )
                .values(locked_by=str(worker_id), locked_at=now, lock_expires_at=expires_at)
                .execution_options(synchronize_session=False)
            ),
        )
        claimed = bool(result.rowcount)
        self.db.expire(job)
        if not claimed:
            logger.info(
                "job_claim_rejected",
                job_id=str(job.id),
                worker_id=str(worker_id),
                held_by=job.locked_by,
            )
        return claimed

    def release(self, job: AnalysisJob) -> AnalysisJob:
        """Drop a job's lock so another worker may take it.

        Args:
            job: The job to unlock.

        Returns:
            The updated job.

        """
        return self.update(job, locked_by=None, locked_at=None, lock_expires_at=None)

    def extend_lock(
        self,
        job: AnalysisJob,
        ttl: int | float | timedelta = DEFAULT_LOCK_TTL_SECONDS,
    ) -> AnalysisJob:
        """Push a held lock's expiry further out during a long stage.

        Args:
            job: The job whose lock to extend.
            ttl: New lifetime from now.

        Returns:
            The updated job.

        """
        lifetime = ttl if isinstance(ttl, timedelta) else timedelta(seconds=float(ttl))
        return self.update(job, lock_expires_at=datetime.now(tz=UTC) + lifetime)

    def increment_attempt(
        self,
        job: AnalysisJob,
        *,
        celery_task_id: str | None = None,
    ) -> AnalysisJob:
        """Record that another attempt at this job has begun.

        Args:
            job: The job being retried.
            celery_task_id: The new broker task id, when it changed.

        Returns:
            The updated job.

        """
        values: dict[str, Any] = {"attempt": int(job.attempt or 0) + 1}
        if celery_task_id is not None:
            values["celery_task_id"] = celery_task_id
        return self.update(job, **values)

    def requeue(self, job: AnalysisJob, *, reason: str | None = None) -> AnalysisJob:
        """Send a job back to the queue, releasing its lock.

        Args:
            job: The job to requeue.
            reason: Optional note recorded on the stage timeline.

        Returns:
            The updated job.

        """
        job.locked_by = None
        job.locked_at = None
        job.lock_expires_at = None
        return self.transition(
            job,
            JobStatus.QUEUED,
            stage=reason or "requeued",
            progress=0,
            queued_at=datetime.now(tz=UTC),
            started_at=None,
        )


def _terminal_statuses() -> Sequence[JobStatus]:
    """Return the terminal statuses in a stable order, for ``IN``/``NOT IN``."""
    return sorted(TERMINAL_JOB_STATUSES, key=lambda status: status.value)
