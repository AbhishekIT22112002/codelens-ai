"""Following an analysis job: polling, history, retry, and the SSE progress stream.

Four endpoints (build-contract section 5). Three are ordinary reads; the fourth,
``GET /jobs/{job_id}/events``, is load-bearing infrastructure and is written to a handful
of rules that are easy to get subtly wrong.

**The path is part of the deployment.** ``infrastructure/nginx/nginx.conf`` disables proxy
buffering only for ``^/api/(v[0-9]+/)?jobs/[^/]+/events/?$``. Rename or re-nest this route
and the stream still *works* in development and silently buffers behind the proxy in
production, which looks exactly like "analysis is stuck". The path is fixed.

**A stream must not pin a database connection.** The pool is
``database_pool_size + database_max_overflow`` connections for the whole API process. A
stream that held its request session would hold one connection for the entire length of an
analysis -- minutes -- so thirty people watching a build would exhaust the pool and every
other request in the process would block. The generator therefore captures **plain values
only** (a job id, an organization id) and opens a short-lived session per poll, closing it
before it sleeps. :func:`_read_snapshot` is where that happens, and it is the single most
important design constraint in this module.

**Every poll re-checks tenancy.** The poll goes through
:meth:`~app.repositories.job.JobRepo.get_for_org`, not ``session.get``, so the join to
``repositories`` that proves ownership is re-evaluated on each read rather than trusted
from the handshake (ADR-0014).

**Blocking work goes to the threadpool.** The stream is ``async def``, so a synchronous
SQLAlchemy read inside it would block the event loop for every other request in the
process. Each poll is dispatched through :func:`starlette.concurrency.run_in_threadpool`.

**The generator always ends.** It stops on a terminal status, on client disconnect
(``await request.is_disconnected()``), on the job disappearing, and -- as a backstop --
after :data:`SSE_MAX_DURATION_SECONDS`, so no code path leaks an open generator.

Frame shapes, all JSON in ``data:``:

* ``progress`` / ``completed`` / ``failed`` / ``cancelled`` --
  a :class:`~app.schemas.analysis.JobEvent`: ``{job_id, status, stage, progress, message, ts}``.
* ``error`` -- ``{job_id, code, message}``; the job became unreadable, or the stream hit
  its own duration cap. The client should reconnect or fall back to polling.
* ``: ping`` -- a bare comment heartbeat, every :data:`SSE_HEARTBEAT_SECONDS`.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Annotated, Final

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, JobDep, OrgDep, PaginationDep, RepoDep, SessionDep
from app.api.v1.analysis import enqueue_job
from app.core.config import settings
from app.core.db import SessionLocal
from app.core.errors import ConflictError
from app.core.logging import get_logger
from app.models.analysis_job import TERMINAL_JOB_STATUSES
from app.models.enums import JobStatus, JobType
from app.repositories import JobRepo
from app.schemas.analysis import JobEvent, JobRead
from app.schemas.common import Page

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import AsyncIterator

    from app.models.analysis_job import AnalysisJob

__all__ = [
    "SSE_HEADERS",
    "SSE_HEARTBEAT_SECONDS",
    "SSE_MAX_DURATION_SECONDS",
    "SSE_POLL_SECONDS",
    "SSE_RECONNECT_DELAY_MS",
    "router",
]

logger = get_logger(__name__)

router = APIRouter()

#: Seconds between database polls. A job transition is committed by the worker the moment
#: it happens, so one second is the difference between the UI feeling live and feeling
#: laggy; it costs one indexed primary-key read per viewer per second.
SSE_POLL_SECONDS: Final[float] = 1.0

#: Seconds of silence after which a ``: ping`` comment is written.
#:
#: Deliberately far below the 60s at which intermediate proxies start dropping idle
#: connections, and below nginx's ``proxy_read_timeout 300s`` for this location. A stage
#: like ``ai_reasoning`` can legitimately emit nothing for minutes; without this the
#: connection would be closed under a job that is progressing perfectly well.
SSE_HEARTBEAT_SECONDS: Final[float] = 15.0

#: Reconnection delay advertised to the browser's ``EventSource`` (milliseconds).
SSE_RECONNECT_DELAY_MS: Final[int] = 3000

#: Hard ceiling on one connection's lifetime. Longer than any analysis is allowed to run
#: (``analysis_timeout_seconds``) plus slack, so it never truncates a healthy job -- it
#: exists so that a wedged job, or a client that stopped reading without closing, cannot
#: hold a generator open forever. Clients reconnect automatically.
SSE_MAX_DURATION_SECONDS: Final[float] = float(settings.analysis_timeout_seconds + 300)

#: Response headers required to get bytes to the browser as they are produced.
#:
#: ``X-Accel-Buffering: no`` is what nginx reads to disable response buffering for this
#: one response; the location block in ``infrastructure/nginx/nginx.conf`` sets it too,
#: but any other reverse proxy in front only sees this one.
SSE_HEADERS: Final[dict[str, str]] = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}

#: The SSE comment used as a heartbeat. Comments are ignored by every conformant client.
_HEARTBEAT_FRAME: Final[str] = ": ping\n\n"

#: Terminal status -> the event name the stream closes with.
_TERMINAL_EVENTS: Final[dict[JobStatus, str]] = {
    JobStatus.COMPLETED: "completed",
    JobStatus.FAILED: "failed",
    JobStatus.CANCELLED: "cancelled",
    JobStatus.DEAD_LETTER: "failed",
}


# ======================================================================================
# Reads
# ======================================================================================


@router.get(
    "/jobs/{job_id}",
    response_model=JobRead,
    summary="Get an analysis job",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such job in the caller's organization."},
    },
)
def get_job(job: JobDep) -> JobRead:
    """Return one analysis job: status, stage, progress, attempt and timings.

    This is the polling fallback for clients that cannot use SSE. Stop polling once
    ``status`` is ``completed``, ``failed``, ``cancelled`` or ``dead_letter`` -- those are
    terminal and the row will not change again on its own.

    Requires: any authenticated, active member of the organization that owns the job's
    repository. A job belonging to another organization is reported as absent (404), not
    forbidden (403), so job ids cannot be probed.
    """
    return JobRead.model_validate(job)


@router.get(
    "/repositories/{repository_id}/jobs",
    response_model=Page[JobRead],
    summary="List a repository's analysis jobs",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such repository in the caller's organization."},
    },
)
def list_repository_jobs(
    repository: RepoDep,
    db: SessionDep,
    pagination: PaginationDep,
    job_status: Annotated[
        JobStatus | None,
        Query(alias="status", description="Only jobs in this status."),
    ] = None,
    job_type: Annotated[
        JobType | None,
        Query(description="Only jobs of this type."),
    ] = None,
) -> Page[JobRead]:
    """Return the repository's job history, newest first.

    Covers both job types -- ``repository_index`` and ``pull_request_analysis`` -- so this
    is the audit trail for everything CodeLens has done to the repository, including the
    runs that failed. Filter with ``?status=`` and ``?job_type=``.

    Requires: any authenticated, active member of the owning organization.
    """
    rows, total = JobRepo(db).recent_for_repository(
        repository.id,
        status=job_status,
        job_type=job_type,
        page=pagination.page,
        page_size=pagination.page_size,
    )
    return Page[JobRead].create(
        items=[JobRead.model_validate(row) for row in rows],
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
    )


# ======================================================================================
# Cancel
# ======================================================================================


@router.post(
    "/jobs/{job_id}/cancel",
    response_model=JobRead,
    summary="Cancel a queued or running job",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such job in the caller's organization."},
        409: {"description": "The job has already finished."},
    },
)
def cancel_job(job: JobDep, db: SessionDep, user: CurrentUser) -> JobRead:
    """Stop a job that is queued or in flight.

    Until this existed the dashboard's only "stop" was the client giving up polling
    after fifteen minutes -- which said "the job may still be running", because it was.
    Refreshing re-attached to it and it looked like the analysis had restarted itself.

    Cancellation is recorded first and revoked second, and that order matters. The row
    moving to ``cancelled`` is what every reader believes: the poll, the SSE stream, the
    reaper (which will not requeue a terminal job) and any worker that later tries to
    claim it. The Celery revoke is best effort on top -- it stops a task that has not
    started yet, and asks a running one to stop at its next checkpoint.

    A worker already inside the analysis is not killed. ``terminate=True`` on a prefork
    pool sends SIGTERM to a child that may be holding a database transaction or a
    half-written index, and a corrupted snapshot is a worse outcome than an analysis
    that runs for another minute before noticing. It releases its lock and finds the job
    terminal when it goes to write the result.

    Refused with **409** once the job is terminal: a completed analysis has an answer
    and there is nothing left to stop.

    Requires: any authenticated, active member of the organization that owns the job's
    repository.
    """
    if job.status in TERMINAL_JOB_STATUSES:
        raise ConflictError(
            "This job has already finished and cannot be cancelled.",
            code="job_already_terminal",
            details={"job_id": str(job.id), "status": job.status.value},
        )

    previous = job.status.value
    celery_task_id = job.celery_task_id

    jobs = JobRepo(db)
    updated = jobs.transition(
        job,
        JobStatus.CANCELLED,
        stage="cancelled",
        error=f"Cancelled by {user.email} from {previous}.",
        error_type="Cancelled",
        # Release the claim in the same statement that ends the job, so nothing can
        # observe a terminal job that still looks locked.
        locked_by=None,
        locked_at=None,
        lock_expires_at=None,
    )
    db.commit()

    if celery_task_id:
        try:
            from app.core.celery_app import celery_app

            celery_app.control.revoke(celery_task_id, terminate=False)
        except Exception as exc:  # noqa: BLE001 - the row is already authoritative
            logger.warning(
                "job_revoke_failed",
                job_id=str(job.id),
                celery_task_id=celery_task_id,
                error=str(exc)[:200],
            )

    logger.info(
        "job_cancelled",
        job_id=str(job.id),
        previous_status=previous,
        user_id=str(user.id),
        celery_task_id=celery_task_id,
    )
    return JobRead.model_validate(updated)


# ======================================================================================
# Retry
# ======================================================================================


@router.post(
    "/jobs/{job_id}/retry",
    response_model=JobRead,
    summary="Retry a failed or wedged job",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such job in the caller's organization."},
        409: {"description": "The job already completed, or is genuinely still running."},
    },
)
def retry_job(job: JobDep, db: SessionDep, user: CurrentUser) -> JobRead:
    """Send a job back to the queue for another attempt.

    Accepted for a job that has ``failed``, been ``cancelled`` or been ``dead_letter``ed,
    for one still sitting in ``queued`` (no worker consumed it), and for one wedged
    mid-stage whose worker died -- detected by an expired ``lock_expires_at``, which is
    exactly the runbook case in ``docs/operations.md`` section 5.

    Refused with **409** in two cases: the job already ``completed`` (its answer exists --
    use ``POST /repositories/{repository_id}/analyze`` with ``{"force": true}`` to re-run
    the commit under a new job, which keeps the original audit trail), or its lock is
    still live, meaning a worker really is working on it right now.

    The retry budget is topped up to at least ``attempt + 1`` so the job can actually
    execute again; the ``attempt`` counter itself is **not** reset, because the history of
    how many times this analysis has been tried is what makes the dead-letter decision
    meaningful. The job keeps its id, so any stream or poll already following it sees the
    new run.

    Requires: any authenticated, active member of the organization that owns the job's
    repository.
    """
    if job.status is JobStatus.COMPLETED:
        raise ConflictError(
            "This job already completed. Re-analyse the commit with "
            'POST /repositories/{repository_id}/analyze and {"force": true}.',
            code="job_already_completed",
            details={"job_id": str(job.id), "status": job.status.value},
        )
    if job.status not in TERMINAL_JOB_STATUSES and _lock_is_live(job):
        raise ConflictError(
            "This job is still being processed by a worker; its lock has not expired.",
            code="job_in_progress",
            details={
                "job_id": str(job.id),
                "status": job.status.value,
                "locked_by": job.locked_by,
                "lock_expires_at": _isoformat(job.lock_expires_at),
            },
        )

    jobs = JobRepo(db)
    budget = max(int(job.max_attempts or 0), int(job.attempt or 0) + 1)
    # Releasing the lock in Python (rather than through JobRepo.release) keeps this one
    # transition atomic with the requeue: a worker must never find a QUEUED row that still
    # looks locked.
    job.locked_by = None
    job.locked_at = None
    job.lock_expires_at = None
    jobs.transition(
        job,
        JobStatus.QUEUED,
        stage="retry_requested",
        progress=0,
        max_attempts=budget,
        error_type=None,
        queued_at=datetime.now(tz=UTC),
        started_at=None,
        completed_at=None,
        duration_ms=None,
    )
    db.commit()

    enqueue_job(db, job)
    logger.info(
        "job_retry_requested",
        job_id=str(job.id),
        repository_id=str(job.repository_id),
        user_id=str(user.id),
        attempt=job.attempt,
        max_attempts=job.max_attempts,
    )
    return JobRead.model_validate(job)


# ======================================================================================
# Server-sent events
# ======================================================================================


@router.get(
    "/jobs/{job_id}/events",
    response_class=StreamingResponse,
    summary="Stream a job's progress (SSE)",
    responses={
        200: {
            "description": (
                "A `text/event-stream`. Named events `progress`, `completed`, `failed` and "
                "`cancelled` carry a JobEvent "
                "(`{job_id, status, stage, progress, message, ts}`); `error` carries "
                "`{job_id, code, message}`. A `: ping` comment is sent every "
                "15s so proxies do not close an idle connection. The stream closes as soon "
                "as the job reaches a terminal status."
            ),
            "content": {"text/event-stream": {}},
        },
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such job in the caller's organization."},
    },
)
async def stream_job_events(
    request: Request,
    job: JobDep,
    organization: OrgDep,
) -> StreamingResponse:
    """Stream one job's progress as server-sent events until it reaches a terminal status.

    Authorisation happens **before** the stream opens: ``job`` is resolved by
    :func:`app.api.deps.get_job_for_user`, so an id belonging to another organization is
    a 404 and no connection is established. Only the job id and the organization id cross
    into the generator; the request's database session does not, and is not held for the
    life of the connection.

    Emits the job's current state immediately on connect, then one event per observed
    change of ``(status, stage, progress)``, then a terminal ``completed`` / ``failed`` /
    ``cancelled`` event, and closes. Clients that cannot use SSE should poll
    ``GET /jobs/{job_id}`` instead.

    Requires: any authenticated, active member of the organization that owns the job's
    repository.
    """
    logger.info(
        "job_event_stream_opened",
        job_id=str(job.id),
        repository_id=str(job.repository_id),
        status=job.status.value,
    )
    return StreamingResponse(
        _job_event_stream(request, job.id, organization.id),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


# ======================================================================================
# Stream internals
# ======================================================================================


@dataclass(frozen=True, slots=True)
class _JobSnapshot:
    """One poll's worth of job state, detached from any :class:`~sqlalchemy.orm.Session`.

    Deliberately plain data. Holding an ORM instance across the stream's ``await`` points
    would either keep a session (and therefore a pooled connection) alive for the length
    of the analysis, or blow up with a ``DetachedInstanceError`` on the first lazy load.
    """

    status: JobStatus
    stage: str | None
    progress: int
    error: str | None
    attempt: int

    @property
    def is_terminal(self) -> bool:
        """Whether the job has reached a state it will not leave on its own."""
        return self.status in TERMINAL_JOB_STATUSES

    @property
    def signature(self) -> tuple[str, str | None, int]:
        """The tuple whose change means "something worth telling the client happened"."""
        return self.status.value, self.stage, self.progress


def _read_snapshot(job_id: uuid.UUID, organization_id: uuid.UUID) -> _JobSnapshot | None:
    """Read one job's state in a session that is opened and closed inside this call.

    **This is the reason the stream scales.** The session lives for one indexed read and
    is closed in the ``finally`` before the caller sleeps, so a viewer costs a pooled
    connection for microseconds per second rather than owning one for the whole analysis.

    The lookup is tenant-scoped on every poll rather than trusting the authorisation done
    when the connection opened -- one extra join, and no window in which a stream reads a
    row it would not be allowed to fetch.

    Args:
        job_id: The job, already authorised for this caller.
        organization_id: The caller's tenant.

    Returns:
        The snapshot, or ``None`` when the job is gone (its repository was deleted).
    """
    db = SessionLocal()
    try:
        job = JobRepo(db).get_for_org(job_id, organization_id)
        if job is None:
            return None
        return _JobSnapshot(
            status=job.status,
            stage=job.stage,
            progress=int(job.progress or 0),
            error=job.error,
            attempt=int(job.attempt or 0),
        )
    except Exception as exc:  # noqa: BLE001 - a failed poll must not kill a live stream
        logger.warning("job_event_poll_failed", job_id=str(job_id), error=str(exc))
        return None
    finally:
        db.close()


async def _job_event_stream(
    request: Request,
    job_id: uuid.UUID,
    organization_id: uuid.UUID,
) -> AsyncIterator[str]:
    """Yield SSE frames for one job until it finishes, the client leaves, or time is up.

    Args:
        request: The live request, polled for client disconnect.
        job_id: The job to follow. A plain UUID: no ORM instance, no session.
        organization_id: The caller's tenant, re-checked on every poll.

    Yields:
        Fully framed SSE strings, each already terminated by a blank line.
    """
    started = monotonic()
    deadline = started + SSE_MAX_DURATION_SECONDS
    last_signature: tuple[str, str | None, int] | None = None
    last_write = started
    reason = "closed"

    # Tell the browser how long to wait before reconnecting, so a dropped connection
    # resumes on our terms rather than on the default three seconds of whichever client.
    yield f"retry: {SSE_RECONNECT_DELAY_MS}\n\n"

    try:
        while True:
            if await request.is_disconnected():
                reason = "client_disconnected"
                return

            snapshot = await run_in_threadpool(_read_snapshot, job_id, organization_id)
            if snapshot is None:
                reason = "job_unavailable"
                yield _error_frame(
                    job_id,
                    "job_unavailable",
                    "The job can no longer be read; it or its repository was deleted.",
                )
                return

            if snapshot.signature != last_signature:
                last_signature = snapshot.signature
                last_write = monotonic()
                yield _event_frame(job_id, snapshot)

            if snapshot.is_terminal:
                reason = snapshot.status.value
                return

            now = monotonic()
            if now - last_write >= SSE_HEARTBEAT_SECONDS:
                last_write = now
                yield _HEARTBEAT_FRAME

            if now >= deadline:
                reason = "stream_timeout"
                yield _error_frame(
                    job_id,
                    "stream_timeout",
                    "The stream reached its maximum duration; reconnect to keep watching.",
                )
                return

            await asyncio.sleep(SSE_POLL_SECONDS)
    finally:
        logger.info(
            "job_event_stream_closed",
            job_id=str(job_id),
            reason=reason,
            duration_seconds=round(monotonic() - started, 3),
        )


def _event_frame(job_id: uuid.UUID, snapshot: _JobSnapshot) -> str:
    """Frame one job state as a named SSE event carrying a ``JobEvent`` payload."""
    event = _TERMINAL_EVENTS.get(snapshot.status, "progress")
    payload = JobEvent(
        job_id=job_id,
        status=snapshot.status,
        stage=snapshot.stage,
        progress=snapshot.progress,
        message=snapshot.error or snapshot.stage,
    )
    return f"event: {event}\ndata: {payload.model_dump_json()}\n\n"


def _error_frame(job_id: uuid.UUID, code: str, message: str) -> str:
    """Frame a stream-level problem that is not a job status."""
    body = f'{{"job_id": "{job_id}", "code": "{code}", "message": "{message}"}}'
    return f"event: error\ndata: {body}\n\n"


# ======================================================================================
# Retry helpers
# ======================================================================================


def _lock_is_live(job: AnalysisJob) -> bool:
    """Whether a worker still holds this job's lock.

    A job with no expiry has no live claim: either it was never claimed, or the worker
    that held it released the row. Naive timestamps are read as UTC, matching every other
    datetime in the schema.

    Args:
        job: The job to inspect.

    Returns:
        ``True`` while the lock is unexpired.
    """
    expires_at = job.lock_expires_at
    if expires_at is None:
        return False
    moment = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=UTC)
    return moment > datetime.now(tz=UTC)


def _isoformat(value: datetime | None) -> str | None:
    """Render a timestamp for an error payload, or ``None``."""
    if value is None:
        return None
    moment = value if value.tzinfo else value.replace(tzinfo=UTC)
    return moment.isoformat()
