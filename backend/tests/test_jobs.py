"""Following an analysis job: polling, history, retry, and the SSE progress stream.

Three of the four endpoints are ordinary reads. The fourth,
``GET /jobs/{job_id}/events``, is infrastructure, and this module tests it as such.

**Why the stream needs real tests.** The generator is ``async``, polls PostgreSQL from a
threadpool, re-checks tenancy on every poll, heartbeats so proxies do not hang up, and --
the property that decides whether the API survives thirty people watching a build --
opens a *short-lived* session per poll instead of holding the request's session for the
length of an analysis. The pool is ``database_pool_size + database_max_overflow``
connections for the whole process; a stream that pinned one would exhaust it and block
every unrelated request. That is asserted here directly, by instrumenting the session
factory the stream calls and watching the engine pool's ``checkedout`` count go up for
the duration of one query and back down before the generator sleeps.

**Two mechanics make these tests deterministic rather than sleepy.**

*Committed fixtures.* The stream deliberately does **not** use the request's session, so
it cannot see rows that live only inside the harness's rolled-back transaction. The
:func:`live_job` fixture therefore writes a genuinely committed tenant, repository and
job through a session of its own and deletes them afterwards. That is what makes the
production code path -- ``SessionLocal()`` -> ``JobRepo.get_for_org`` -- run for real.

*The poll hook drives the job.* Instead of sleeping in one thread while another mutates
the job, the instrumented session factory advances the job's state on a scripted poll
number, immediately before handing the stream its session. The stream drives its own
timeline, so there are no races and no wall-clock waits: the intervals are patched down
to milliseconds and the whole SSE section runs in well under a second.

**Nothing here can hang the suite.** Starlette's ``TestClient`` runs the ASGI app to
completion before it returns a response -- there is no incremental reading -- so every
request that opens a stream is issued from a worker thread with a hard join timeout, and
a generator that fails to close fails the test instead of wedging the run.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.api.v1 import analysis as analysis_module, jobs as jobs_module
from app.core.db import SessionLocal
from app.models import AnalysisJob, Organization, Repository, User, UserRole
from app.models.enums import JobStatus, JobType
from app.schemas.analysis import JobEvent, JobRead
from tests import factories
from tests.factories import make_analysis_job, make_pull_request, make_repository, unique

#: Wall-clock ceiling on one streaming request. Every SSE test is issued from a worker
#: thread and joined with this timeout, so a stream that never closes fails loudly.
STREAM_TIMEOUT_SECONDS = 20.0

#: Poll/heartbeat intervals used while streaming, patched over the production constants.
FAST_POLL_SECONDS = 0.02
FAST_HEARTBEAT_SECONDS = 0.005


def _job_url(job_id: uuid.UUID | str, suffix: str = "") -> str:
    """URL of one job-scoped route."""
    return f"/api/v1/jobs/{job_id}{suffix}"


def _repository_jobs_url(repository_id: uuid.UUID | str) -> str:
    """URL of a repository's job history."""
    return f"/api/v1/repositories/{repository_id}/jobs"


# ==================================================================== GET /jobs/{id} ==


def test_get_job_returns_its_status_and_timings(
    authed_client: TestClient,
    analysis_job: AnalysisJob,
    repository: Repository,
) -> None:
    """The polling fallback: everything a client needs to render progress."""
    response = authed_client.get(_job_url(analysis_job.id))

    assert response.status_code == 200
    job = JobRead.model_validate(response.json())
    assert job.id == analysis_job.id
    assert job.repository_id == repository.id
    assert job.job_type is JobType.REPOSITORY_INDEX
    assert job.status is JobStatus.QUEUED
    assert job.progress == 0
    assert job.attempt == 0
    assert job.max_attempts == 3
    assert job.commit_sha == analysis_job.commit_sha
    assert job.queued_at is not None
    assert job.started_at is None
    assert job.completed_at is None


def test_get_job_reports_a_pull_request_analysis_job(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """A PR-analysis job carries the pull request it belongs to."""
    pull_request = make_pull_request(db_session, repository=repository, number=7)
    job = make_analysis_job(
        db_session,
        repository=repository,
        job_type=JobType.PULL_REQUEST_ANALYSIS,
        pull_request=pull_request,
        status=JobStatus.AI_REASONING,
        stage="ai_reasoning",
        progress=70,
    )

    response = authed_client.get(_job_url(job.id))

    assert response.status_code == 200
    body = JobRead.model_validate(response.json())
    assert body.job_type is JobType.PULL_REQUEST_ANALYSIS
    assert body.pull_request_id == pull_request.id
    assert body.stage == "ai_reasoning"
    assert body.progress == 70


def test_get_job_requires_authentication(
    client: TestClient,
    analysis_job: AnalysisJob,
) -> None:
    """Job state is tenant data."""
    response = client.get(_job_url(analysis_job.id))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_missing"


def test_get_job_of_another_organization_is_absent(
    other_org_client: TestClient,
    analysis_job: AnalysisJob,
    other_org_user: User,
) -> None:
    """404, not 403, so job ids cannot be probed for existence."""
    response = other_org_client.get(_job_url(analysis_job.id))

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "AnalysisJob"


def test_a_foreign_job_looks_exactly_like_an_absent_one(
    other_org_client: TestClient,
    analysis_job: AnalysisJob,
) -> None:
    """Only the id the caller supplied distinguishes the two bodies."""
    absent_id = uuid.uuid4()

    foreign = other_org_client.get(_job_url(analysis_job.id))
    absent = other_org_client.get(_job_url(absent_id))

    foreign_error = foreign.json()["error"]
    absent_error = absent.json()["error"]
    assert foreign.status_code == absent.status_code == 404
    assert foreign_error["code"] == absent_error["code"]
    assert foreign_error["message"] == absent_error["message"]
    assert foreign_error["details"]["resource"] == absent_error["details"]["resource"]
    assert foreign_error["details"]["id"] == str(analysis_job.id)
    assert absent_error["details"]["id"] == str(absent_id)


# ============================================================== POST /jobs/{id}/retry ==


@dataclass
class DispatchRecorder:
    """Records retries instead of talking to a broker."""

    jobs: list[uuid.UUID] = field(default_factory=list)

    @property
    def count(self) -> int:
        """How many dispatches happened."""
        return len(self.jobs)

    def __call__(self, job: AnalysisJob, **_: Any) -> str:
        """Record one dispatch and hand back a task id."""
        self.jobs.append(job.id)
        return "retry-task-id"


@pytest.fixture(autouse=True)
def dispatch(monkeypatch: pytest.MonkeyPatch) -> Iterator[DispatchRecorder]:
    """Stub the Celery seam for every test in this module.

    ``app.api.v1.jobs`` retries through ``app.api.v1.analysis.enqueue_job``, which calls
    the ``dispatch_job`` name in *that* module -- so that is the single seam to patch.
    """
    recorder = DispatchRecorder()
    monkeypatch.setattr(analysis_module, "dispatch_job", recorder)
    yield recorder


def test_retry_requeues_a_failed_job(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """The runbook case: a failed job goes back to the queue under the same id."""
    job = make_analysis_job(
        db_session,
        repository=repository,
        status=JobStatus.FAILED,
        attempt=2,
        max_attempts=3,
        progress=55,
        stage="parsing",
        error="parser exploded",
        error_type="ValueError",
        started_at=datetime.now(UTC) - timedelta(minutes=4),
        completed_at=datetime.now(UTC) - timedelta(minutes=1),
        duration_ms=180_000,
    )

    response = authed_client.post(_job_url(job.id, "/retry"))

    assert response.status_code == 200
    body = JobRead.model_validate(response.json())
    assert body.id == job.id
    assert body.status is JobStatus.QUEUED
    assert body.stage == "retry_requested"
    assert body.progress == 0
    assert body.started_at is None
    assert body.completed_at is None
    assert body.duration_ms is None
    assert body.queued_at is not None

    # The attempt history is what makes the dead-letter decision meaningful, so it is
    # kept; only the budget is topped up so the job can actually execute again.
    assert body.attempt == 2
    assert body.max_attempts >= 3

    db_session.refresh(job)
    assert job.status is JobStatus.QUEUED
    assert job.error_type is None
    assert job.locked_by is None
    assert job.locked_at is None
    assert job.lock_expires_at is None
    assert dispatch.jobs == [job.id]


def test_retry_tops_up_an_exhausted_retry_budget(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """A job with no attempts left would dead-letter immediately without this."""
    job = make_analysis_job(
        db_session,
        repository=repository,
        status=JobStatus.FAILED,
        attempt=3,
        max_attempts=3,
    )

    response = authed_client.post(_job_url(job.id, "/retry"))

    assert response.status_code == 200
    body = response.json()
    assert body["attempt"] == 3
    assert body["max_attempts"] >= 4


def test_retry_refuses_a_completed_job(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """Its answer already exists; re-running a commit is what ``force`` is for."""
    job = make_analysis_job(
        db_session,
        repository=repository,
        status=JobStatus.COMPLETED,
        progress=100,
    )

    response = authed_client.post(_job_url(job.id, "/retry"))

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "job_already_completed"
    assert error["details"]["job_id"] == str(job.id)
    assert error["details"]["status"] == JobStatus.COMPLETED.value
    assert "force" in error["message"]

    db_session.refresh(job)
    assert job.status is JobStatus.COMPLETED
    assert dispatch.count == 0


def test_retry_refuses_a_job_a_worker_still_holds(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """A live lock means a worker really is working on it right now."""
    job = make_analysis_job(
        db_session,
        repository=repository,
        status=JobStatus.PARSING,
        progress=30,
    )
    job.locked_by = "worker@host-1"
    job.locked_at = datetime.now(UTC)
    job.lock_expires_at = datetime.now(UTC) + timedelta(minutes=5)
    db_session.flush()

    response = authed_client.post(_job_url(job.id, "/retry"))

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "job_in_progress"
    assert error["details"]["job_id"] == str(job.id)
    assert error["details"]["locked_by"] == "worker@host-1"
    assert error["details"]["lock_expires_at"] is not None

    db_session.refresh(job)
    assert job.status is JobStatus.PARSING
    assert dispatch.count == 0


def test_retry_rescues_a_job_whose_worker_died(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """An expired lock is the wedged-job case from the operations runbook."""
    job = make_analysis_job(
        db_session,
        repository=repository,
        status=JobStatus.GRAPH_BUILDING,
        progress=45,
    )
    job.locked_by = "worker@host-2"
    job.locked_at = datetime.now(UTC) - timedelta(hours=2)
    job.lock_expires_at = datetime.now(UTC) - timedelta(minutes=30)
    db_session.flush()

    response = authed_client.post(_job_url(job.id, "/retry"))

    assert response.status_code == 200
    assert response.json()["status"] == JobStatus.QUEUED.value

    db_session.refresh(job)
    assert job.locked_by is None
    assert job.lock_expires_at is None
    assert dispatch.jobs == [job.id]


@pytest.mark.parametrize(
    "status",
    [JobStatus.QUEUED, JobStatus.CANCELLED, JobStatus.DEAD_LETTER, JobStatus.FAILED],
)
def test_retry_accepts_every_documented_status(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
    status: JobStatus,
) -> None:
    """Queued, cancelled, dead-lettered and failed jobs may all be sent back."""
    job = make_analysis_job(db_session, repository=repository, status=status)

    response = authed_client.post(_job_url(job.id, "/retry"))

    assert response.status_code == 200
    assert response.json()["status"] == JobStatus.QUEUED.value
    assert dispatch.jobs == [job.id]


def test_retry_keeps_the_job_id_so_watchers_follow_the_new_run(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """A stream or poll already following the job must not have to reconnect."""
    job = make_analysis_job(db_session, repository=repository, status=JobStatus.FAILED)
    original_id = job.id

    response = authed_client.post(_job_url(job.id, "/retry"))

    assert response.status_code == 200
    assert response.json()["id"] == str(original_id)
    assert authed_client.get(_job_url(original_id)).status_code == 200


def test_retry_survives_a_broker_outage(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The requeue is already committed, so a dead broker is not the caller's problem."""

    def _explode(_job: AnalysisJob, **_kwargs: Any) -> str:
        raise RuntimeError("redis is down")

    monkeypatch.setattr(analysis_module, "dispatch_job", _explode)
    job = make_analysis_job(db_session, repository=repository, status=JobStatus.FAILED)

    response = authed_client.post(_job_url(job.id, "/retry"))

    assert response.status_code == 200
    assert response.json()["status"] == JobStatus.QUEUED.value
    db_session.refresh(job)
    assert job.status is JobStatus.QUEUED


def test_retry_of_another_organizations_job_is_absent(
    other_org_client: TestClient,
    db_session: Session,
    analysis_job: AnalysisJob,
    other_org_user: User,
    dispatch: DispatchRecorder,
) -> None:
    """404, and nothing is queued on the other tenant's behalf."""
    response = other_org_client.post(_job_url(analysis_job.id, "/retry"))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert dispatch.count == 0

    db_session.refresh(analysis_job)
    assert analysis_job.status is JobStatus.QUEUED


def test_retry_requires_authentication(
    client: TestClient,
    analysis_job: AnalysisJob,
    dispatch: DispatchRecorder,
) -> None:
    """Anonymous callers cannot spend a tenant's analysis budget."""
    response = client.post(_job_url(analysis_job.id, "/retry"))

    assert response.status_code == 401
    assert dispatch.count == 0


# ============================================== GET /repositories/{id}/jobs ==


def _make_history(db: Session, repository: Repository, count: int) -> list[AnalysisJob]:
    """Create ``count`` jobs with strictly increasing ``created_at`` values.

    ``created_at`` is ``server_default=now()``, which in PostgreSQL is the *transaction*
    timestamp -- identical for every row a test writes. Ordering by it would then be
    arbitrary, so the timestamps are set explicitly, oldest first.
    """
    base = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    created: list[AnalysisJob] = []
    for index in range(count):
        job = make_analysis_job(db, repository=repository, stage=f"stage-{index}")
        job.created_at = base + timedelta(minutes=index)
        created.append(job)
    db.flush()
    return created


def test_list_repository_jobs_is_newest_first(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """The audit trail reads top-down from the most recent run."""
    history = _make_history(db_session, repository, 3)

    response = authed_client.get(_repository_jobs_url(repository.id))

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert [item["id"] for item in body["items"]] == [str(job.id) for job in reversed(history)]
    for item in body["items"]:
        JobRead.model_validate(item)


def test_list_repository_jobs_paginates(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """Five jobs at ``page_size=2`` are three pages: 2 + 2 + 1, with no overlap."""
    history = _make_history(db_session, repository, 5)

    pages = [
        authed_client.get(
            _repository_jobs_url(repository.id),
            params={"page": number, "page_size": 2},
        )
        for number in (1, 2, 3)
    ]

    assert [page.status_code for page in pages] == [200, 200, 200]
    for number, page in zip((1, 2, 3), pages, strict=True):
        body = page.json()
        assert body["total"] == 5
        assert body["pages"] == 3
        assert body["page"] == number
        assert body["page_size"] == 2

    assert [len(page.json()["items"]) for page in pages] == [2, 2, 1]
    seen = [item["id"] for page in pages for item in page.json()["items"]]
    assert len(set(seen)) == 5
    assert seen == [str(job.id) for job in reversed(history)]


def test_list_repository_jobs_rejects_an_oversized_page(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """``page_size`` is capped at 100 server-side, here as everywhere else."""
    response = authed_client.get(
        _repository_jobs_url(repository.id),
        params={"page_size": 101},
    )

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert any("page_size" in detail["loc"] for detail in error["details"])


def test_list_repository_jobs_filters_by_status_and_type(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """``?status=`` and ``?job_type=`` narrow the history to one kind of run."""
    queued = make_analysis_job(db_session, repository=repository)
    failed = make_analysis_job(db_session, repository=repository, status=JobStatus.FAILED)
    pull_request = make_pull_request(db_session, repository=repository, number=11)
    pr_job = make_analysis_job(
        db_session,
        repository=repository,
        job_type=JobType.PULL_REQUEST_ANALYSIS,
        pull_request=pull_request,
    )

    by_status = authed_client.get(
        _repository_jobs_url(repository.id),
        params={"status": JobStatus.FAILED.value},
    )
    by_type = authed_client.get(
        _repository_jobs_url(repository.id),
        params={"job_type": JobType.PULL_REQUEST_ANALYSIS.value},
    )

    assert [item["id"] for item in by_status.json()["items"]] == [str(failed.id)]
    assert by_status.json()["total"] == 1
    assert [item["id"] for item in by_type.json()["items"]] == [str(pr_job.id)]
    assert str(queued.id) not in by_type.text


def test_list_repository_jobs_rejects_an_unknown_status(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """The filter is an enum, so a typo is a 422 rather than an empty page."""
    response = authed_client.get(
        _repository_jobs_url(repository.id),
        params={"status": "nearly_done"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_list_repository_jobs_never_leaks_another_repositorys_history(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
    repository: Repository,
) -> None:
    """Scoping is by repository, not merely by tenant."""
    make_analysis_job(db_session, repository=repository)
    sibling = make_repository(db_session, organization=org, full_name="acme-eng/sibling")
    make_analysis_job(db_session, repository=sibling)

    response = authed_client.get(_repository_jobs_url(repository.id))

    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["repository_id"] == str(repository.id)


def test_list_repository_jobs_of_another_organization_is_absent(
    other_org_client: TestClient,
    repository: Repository,
    analysis_job: AnalysisJob,
    other_org_user: User,
) -> None:
    """A foreign repository id 404s before any job is listed."""
    response = other_org_client.get(_repository_jobs_url(repository.id))

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "Repository"
    assert str(analysis_job.id) not in response.text


# ============================================================ the SSE stream ==
#
# Everything below drives GET /jobs/{job_id}/events.


@dataclass
class Frame:
    """One parsed server-sent-event frame."""

    event: str | None = None
    data: str | None = None
    retry: int | None = None
    comment: str | None = None

    @property
    def payload(self) -> dict[str, Any]:
        """The ``data:`` line parsed as JSON."""
        assert self.data is not None, "frame carries no data line"
        parsed = json.loads(self.data)
        assert isinstance(parsed, dict)
        return parsed


def parse_frames(body: str) -> list[Frame]:
    """Split an SSE body into frames.

    Args:
        body: The whole ``text/event-stream`` response body.

    Returns:
        One :class:`Frame` per blank-line-terminated block, in order.
    """
    frames: list[Frame] = []
    for block in body.split("\n\n"):
        if not block.strip():
            continue
        frame = Frame()
        for line in block.splitlines():
            if line.startswith(":"):
                frame.comment = line[1:].strip()
            elif line.startswith("event:"):
                frame.event = line[len("event:") :].strip()
            elif line.startswith("data:"):
                frame.data = line[len("data:") :].strip()
            elif line.startswith("retry:"):
                frame.retry = int(line[len("retry:") :].strip())
        frames.append(frame)
    return frames


@dataclass
class LiveJob:
    """A committed tenant + repository + job, reachable from a fresh connection.

    The stream opens its own ``SessionLocal()``, so it cannot see rows that exist only
    inside the harness's rolled-back transaction. Everything here is really committed
    (and really deleted afterwards).
    """

    organization_id: uuid.UUID
    foreign_organization_id: uuid.UUID
    user_id: uuid.UUID
    repository_id: uuid.UUID
    job_id: uuid.UUID
    headers: dict[str, str]

    def update_job(self, **fields: Any) -> None:
        """Commit field changes to the job row through a session of its own."""
        with SessionLocal() as session:
            job = session.get(AnalysisJob, self.job_id)
            assert job is not None
            for name, value in fields.items():
                setattr(job, name, value)
            session.commit()

    def hand_repository_to_another_tenant(self) -> None:
        """Move the repository into a different organization, mid-stream.

        The stream's tenancy filter joins ``analysis_jobs`` to ``repositories``, so after
        this the job must stop being readable -- which only holds if ownership is
        re-evaluated on every poll rather than trusted from the handshake.
        """
        with SessionLocal() as session:
            repository = session.get(Repository, self.repository_id)
            assert repository is not None
            repository.organization_id = self.foreign_organization_id
            session.commit()

    def delete_job(self) -> None:
        """Delete the job row, mid-stream."""
        with SessionLocal() as session:
            session.execute(
                text("DELETE FROM analysis_jobs WHERE id = :id"),
                {"id": str(self.job_id)},
            )
            session.commit()


@pytest.fixture()
def live_job(
    db_engine: Engine,
    auth_headers_for: Callable[..., dict[str, str]],
) -> Iterator[LiveJob]:
    """A committed organization, owner, repository and ``QUEUED`` job.

    Committed on purpose: ``_read_snapshot`` opens a brand-new session on a brand-new
    connection, which by design cannot see the harness's uncommitted transaction. Rows
    are removed in teardown, in dependency order, under a statement timeout so a lock
    wait fails loudly instead of hanging the run.
    """
    session = SessionLocal()
    try:
        organization = factories.make_organization(session, name=unique("SSE Tenant"))
        foreign = factories.make_organization(session, name=unique("SSE Other Tenant"))
        user = factories.make_user(
            session,
            organization=organization,
            email=f"{unique('sse-watcher')}@example.com",
            role=UserRole.OWNER,
        )
        repository = factories.make_repository(
            session,
            organization=organization,
            full_name=f"sse-org/{unique('repo')}",
        )
        job = factories.make_analysis_job(
            session,
            repository=repository,
            status=JobStatus.QUEUED,
            stage="queued",
            progress=0,
        )
        session.commit()
        live = LiveJob(
            organization_id=organization.id,
            foreign_organization_id=foreign.id,
            user_id=user.id,
            repository_id=repository.id,
            job_id=job.id,
            headers=auth_headers_for(user),
        )
    finally:
        session.close()

    try:
        yield live
    finally:
        with SessionLocal() as cleanup:
            cleanup.execute(text("SET LOCAL statement_timeout = '10s'"))
            cleanup.execute(
                text("DELETE FROM analysis_jobs WHERE repository_id = :repository_id"),
                {"repository_id": str(live.repository_id)},
            )
            cleanup.execute(
                text("DELETE FROM repositories WHERE id = :repository_id"),
                {"repository_id": str(live.repository_id)},
            )
            cleanup.execute(
                text("DELETE FROM users WHERE id = :user_id"),
                {"user_id": str(live.user_id)},
            )
            cleanup.execute(
                text("DELETE FROM organizations WHERE id = ANY(:ids)"),
                {"ids": [str(live.organization_id), str(live.foreign_organization_id)]},
            )
            cleanup.commit()


class PollSessionRecorder:
    """Instruments the session factory ``_read_snapshot`` calls.

    Wraps the real ``SessionLocal`` so the production code path is untouched, and records
    what the stream actually costs: how many sessions it opened, how many it closed, how
    many were ever alive at once, and the engine pool's ``checkedout`` count both while a
    poll's session held its connection and immediately after it gave it back.

    ``on_poll`` drives the job's state from inside the stream's own loop, which is what
    makes these tests deterministic without sleeping in a second thread.

    Attributes:
        opened: Sessions constructed.
        closed: Sessions closed.
        max_live: Greatest number of simultaneously open sessions.
        checkedout_in_use: Pool checkout count sampled while each poll held its session.
        checkedout_after_close: Pool checkout count sampled right after each close.
        errors: Anything an ``on_poll`` hook raised (asserted empty by every test).
    """

    def __init__(
        self,
        engine: Engine,
        factory: Callable[[], Session],
        on_poll: dict[int, Callable[[], None]] | None = None,
    ) -> None:
        self._engine = engine
        self._factory = factory
        self._on_poll = dict(on_poll or {})
        self.opened = 0
        self.closed = 0
        self.live = 0
        self.max_live = 0
        self.checkedout_in_use: list[int] = []
        self.checkedout_after_close: list[int] = []
        self.errors: list[BaseException] = []

    def __call__(self) -> Session:
        """Run this poll's hook, then hand the stream an instrumented real session."""
        self.opened += 1
        hook = self._on_poll.get(self.opened)
        if hook is not None:
            try:
                hook()
            except BaseException as exc:  # noqa: BLE001 - surfaced as a test failure
                self.errors.append(exc)

        session = self._factory()
        self.live += 1
        self.max_live = max(self.max_live, self.live)
        real_close = session.close

        def _close() -> None:
            # Sampled *before* the close: the session has run its query, so its
            # connection is still checked out of the pool.
            self.checkedout_in_use.append(self._engine.pool.checkedout())
            real_close()
            self.live -= 1
            self.closed += 1
            self.checkedout_after_close.append(self._engine.pool.checkedout())

        session.close = _close  # type: ignore[method-assign]
        return session


@pytest.fixture()
def fast_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the stream's timing constants so a whole run takes milliseconds."""
    monkeypatch.setattr(jobs_module, "SSE_POLL_SECONDS", FAST_POLL_SECONDS)
    monkeypatch.setattr(jobs_module, "SSE_HEARTBEAT_SECONDS", FAST_HEARTBEAT_SECONDS)


@pytest.fixture()
def poll_sessions(
    db_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., PollSessionRecorder]:
    """Return an installer for the instrumented session factory.

    Usage::

        recorder = poll_sessions({3: live_job.finish})
    """

    def _install(on_poll: dict[int, Callable[[], None]] | None = None) -> PollSessionRecorder:
        recorder = PollSessionRecorder(db_engine, jobs_module.SessionLocal, on_poll)
        monkeypatch.setattr(jobs_module, "SessionLocal", recorder)
        return recorder

    return _install


def stream(client: TestClient, url: str, headers: dict[str, str]) -> Any:
    """Issue one streaming request from a worker thread with a hard timeout.

    Starlette's ``TestClient`` runs the ASGI application to completion before it returns,
    so a generator that never ends would block forever. Running the request off the main
    thread and joining with a timeout turns that into a failed test.

    Args:
        client: The (anonymous) test client.
        url: The stream URL.
        headers: Bearer headers for the caller.

    Returns:
        The completed ``httpx.Response``.
    """
    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            box["response"] = client.get(url, headers=headers)
        except BaseException as exc:  # noqa: BLE001 - re-raised on the main thread
            box["error"] = exc

    worker = threading.Thread(target=_run, name="sse-stream", daemon=True)
    worker.start()
    worker.join(STREAM_TIMEOUT_SECONDS)
    if worker.is_alive():
        pytest.fail(
            f"the SSE stream did not close within {STREAM_TIMEOUT_SECONDS}s; "
            "the generator is not terminating"
        )
    if "error" in box:
        raise box["error"]
    return box["response"]


def test_stream_declares_the_headers_that_defeat_proxy_buffering(
    client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """Without these three headers the stream silently buffers behind nginx.

    ``X-Accel-Buffering: no`` is what nginx reads to turn buffering off for this one
    response, and the location block only covers this exact path -- a stream that looks
    fine in development and stalls in production is the failure this guards.
    """
    poll_sessions()
    live_job.update_job(status=JobStatus.COMPLETED, progress=100, stage="completed")

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["connection"] == "keep-alive"


def test_stream_opens_with_a_reconnect_hint_then_the_current_state(
    client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """The first frame sets the browser's reconnect delay; the second is the job."""
    poll_sessions()

    live_job.update_job(status=JobStatus.PARSING, progress=35, stage="parsing")
    # Terminate on the second poll so the request completes.
    recorder = poll_sessions(
        {2: lambda: live_job.update_job(status=JobStatus.COMPLETED, progress=100)}
    )

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)
    frames = parse_frames(response.text)

    assert recorder.errors == []
    assert frames[0].retry == jobs_module.SSE_RECONNECT_DELAY_MS
    assert frames[1].event == "progress"

    first = JobEvent.model_validate(frames[1].payload)
    assert first.job_id == live_job.job_id
    assert first.status is JobStatus.PARSING
    assert first.stage == "parsing"
    assert first.progress == 35
    assert first.ts.tzinfo is not None


def test_stream_emits_progress_then_a_terminal_frame_and_closes(
    client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """One event per observed change of ``(status, stage, progress)``, then the end.

    The job is walked through three states from inside the stream's own poll loop, so
    the sequence of frames is exactly reproducible.
    """
    recorder = poll_sessions(
        {
            2: lambda: live_job.update_job(status=JobStatus.PARSING, stage="parsing", progress=40),
            3: lambda: live_job.update_job(
                status=JobStatus.COMPLETED, stage="completed", progress=100
            ),
        }
    )

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)
    frames = parse_frames(response.text)

    assert recorder.errors == []
    assert response.status_code == 200

    events = [frame for frame in frames if frame.event]
    assert [frame.event for frame in events] == ["progress", "progress", "completed"]

    parsed = [JobEvent.model_validate(frame.payload) for frame in events]
    assert [event.status for event in parsed] == [
        JobStatus.QUEUED,
        JobStatus.PARSING,
        JobStatus.COMPLETED,
    ]
    assert [event.progress for event in parsed] == [0, 40, 100]
    assert all(event.job_id == live_job.job_id for event in parsed)

    # The terminal frame is the last thing on the wire: the generator returned rather
    # than continuing to poll a job that will never change again.
    assert events[-1] is frames[-1]


@pytest.mark.parametrize(
    ("status", "expected_event"),
    [
        (JobStatus.COMPLETED, "completed"),
        (JobStatus.FAILED, "failed"),
        (JobStatus.CANCELLED, "cancelled"),
        (JobStatus.DEAD_LETTER, "failed"),
    ],
)
def test_stream_closes_immediately_on_a_job_that_is_already_terminal(
    client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
    status: JobStatus,
    expected_event: str,
) -> None:
    """Every terminal status maps to its documented event name and ends the stream."""
    recorder = poll_sessions()
    live_job.update_job(status=status, stage=status.value, progress=100)

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)
    frames = parse_frames(response.text)

    assert recorder.errors == []
    assert recorder.opened == 1, "a terminal job must cost exactly one poll"
    assert frames[-1].event == expected_event
    assert JobEvent.model_validate(frames[-1].payload).status is status


def test_stream_sends_a_heartbeat_while_a_job_is_quiet(
    client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """A stage can legitimately emit nothing for minutes; the ping keeps proxies away.

    The heartbeat interval is patched down to milliseconds rather than waited out, so
    this asserts the real behaviour without a fifteen-second test.
    """
    recorder = poll_sessions(
        {6: lambda: live_job.update_job(status=JobStatus.COMPLETED, progress=100)}
    )

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)
    frames = parse_frames(response.text)

    assert recorder.errors == []
    comments = [frame for frame in frames if frame.comment is not None]
    assert comments, "no heartbeat was sent during five quiet polls"
    assert all(frame.comment == "ping" for frame in comments)
    assert all(frame.data is None and frame.event is None for frame in comments)

    # The job never changed while it was quiet, so exactly one progress frame precedes
    # the heartbeats and the terminal frame follows them.
    events = [frame.event for frame in frames if frame.event]
    assert events == ["progress", "completed"]


def test_stream_stops_when_the_job_disappears(
    client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """A deleted repository takes its jobs with it; the stream says so and ends."""
    recorder = poll_sessions({2: live_job.delete_job})

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)
    frames = parse_frames(response.text)

    assert recorder.errors == []
    assert frames[-1].event == "error"
    payload = frames[-1].payload
    assert payload["code"] == "job_unavailable"
    assert payload["job_id"] == str(live_job.job_id)


def test_stream_rechecks_tenancy_on_every_poll(
    client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """Authorisation is not a handshake that stays true for the life of the connection.

    The repository is handed to another organization while the stream is running. The
    job row still exists and its id has not changed -- only its ownership has -- so the
    stream may only keep reading it if it re-evaluates the tenant join per poll, which
    it must not.
    """
    recorder = poll_sessions({2: live_job.hand_repository_to_another_tenant})

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)
    frames = parse_frames(response.text)

    assert recorder.errors == []
    assert recorder.opened >= 2
    assert frames[-1].event == "error"
    assert frames[-1].payload["code"] == "job_unavailable"


def test_stream_gives_up_at_its_own_duration_cap(
    client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wedged job must not hold a generator open forever; clients reconnect."""
    monkeypatch.setattr(jobs_module, "SSE_MAX_DURATION_SECONDS", 0.15)
    recorder = poll_sessions()

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)
    frames = parse_frames(response.text)

    assert recorder.errors == []
    assert frames[-1].event == "error"
    assert frames[-1].payload["code"] == "stream_timeout"
    assert "reconnect" in frames[-1].payload["message"]


def test_stream_does_not_hold_a_database_session_for_its_lifetime(
    client: TestClient,
    db_engine: Engine,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """The single most important property of the stream, asserted three ways.

    The API process shares ``database_pool_size + database_max_overflow`` connections. A
    stream that kept its session would own one for the whole analysis -- minutes -- so a
    handful of viewers would exhaust the pool and block every unrelated request in the
    process.

    Observed through the session factory the stream actually calls:

    * one session **per poll**, not one for the connection (``opened`` grows with polls);
    * every session is closed, and never more than one is alive at a time;
    * the engine pool's ``checkedout`` count rises by exactly one while a poll holds its
      connection and returns to the baseline before the generator sleeps.
    """
    recorder = poll_sessions(
        {5: lambda: live_job.update_job(status=JobStatus.COMPLETED, progress=100)}
    )
    baseline = db_engine.pool.checkedout()

    response = stream(client, _job_url(live_job.job_id, "/events"), live_job.headers)

    assert response.status_code == 200
    assert recorder.errors == []

    # A session per poll, not one held open across them.
    assert recorder.opened >= 5, recorder.opened
    assert recorder.closed == recorder.opened
    assert recorder.live == 0
    assert recorder.max_live == 1, "the stream had more than one session open at once"

    # Each poll borrowed exactly one connection and gave it straight back.
    assert recorder.checkedout_in_use, "no poll ever checked a connection out"
    assert all(count == baseline + 1 for count in recorder.checkedout_in_use), (
        recorder.checkedout_in_use,
        baseline,
    )
    assert all(count == baseline for count in recorder.checkedout_after_close), (
        recorder.checkedout_after_close,
        baseline,
    )

    # And nothing was left checked out when the generator finished.
    assert db_engine.pool.checkedout() == baseline


def test_stream_of_another_organizations_job_is_404_before_anything_streams(
    other_org_client: TestClient,
    live_job: LiveJob,
    fast_stream: None,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """Authorisation happens before the response starts, so no connection is opened.

    A 404 rendered as an SSE ``error`` frame would be a 200: the client would treat the
    stream as established and sit there waiting. The refusal has to be the status line.
    """
    recorder = poll_sessions()

    response = stream(
        other_org_client,
        _job_url(live_job.job_id, "/events"),
        {},
    )

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert "text/event-stream" not in response.headers["content-type"]
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "AnalysisJob"
    assert recorder.opened == 0, "the stream generator ran for an unauthorised caller"


def test_stream_requires_authentication(
    client: TestClient,
    live_job: LiveJob,
    poll_sessions: Callable[..., PollSessionRecorder],
) -> None:
    """An anonymous caller is refused with 401, not with an empty event stream."""
    recorder = poll_sessions()

    response = client.get(_job_url(live_job.job_id, "/events"))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_missing"
    assert recorder.opened == 0
