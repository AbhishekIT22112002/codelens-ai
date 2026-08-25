"""Starting a repository index, and reading the snapshot it produced.

Two endpoints, and the one that matters is ``POST /repositories/{id}/analyze``. Three of
its properties are load-bearing enough that a regression in any of them is a production
incident rather than a bug:

**It is idempotent (ADR-0007).** ``analysis_jobs.idempotency_key`` is
``sha256(job_type, repository_id, commit_sha, base_sha)`` behind a unique constraint, so
clicking "Analyse" twice must return the *same* job and dispatch *one* Celery task. The
duplicate that gets through is not a wasted CPU cycle -- it is a second LLM bill and a
second round of identical comments on somebody's pull request. Every test here that
counts dispatches is guarding that.

**It commits before it dispatches.** Redis is faster than a PostgreSQL commit, so a task
enqueued first can start, fail to find its own row, and leave a job queued forever.
:func:`test_the_job_row_is_committed_before_the_task_is_dispatched` puts the session's
``after_commit`` event and the dispatch itself on one timeline and asserts their order.

**A broker outage still answers 202.** The job row is already durable and
``codelens.reap_stale_jobs`` will pick it up; raising here would report a failure for
work that is, in fact, recorded.

The Celery seam is stubbed at ``app.api.v1.analysis.dispatch_job`` -- the module-global
that :func:`app.api.v1.analysis.enqueue_job` calls -- so the route, the idempotency layer
and the job repository all run for real and only the broker is gone.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.v1 import analysis as analysis_module
from app.api.v1.analysis import MAX_COMMIT_SHA_LENGTH
from app.models import AnalysisJob, Repository, RepositoryVersion, User
from app.models.enums import JobStatus, JobType, RepositoryVersionStatus
from app.schemas.analysis import JobRead
from app.schemas.version import RepositoryVersionRead
from app.workers.idempotency import build_idempotency_key
from tests.factories import make_analysis_job, make_repository_version


def _analyze_url(repository_id: uuid.UUID | str) -> str:
    """URL of the enqueue endpoint for one repository."""
    return f"/api/v1/repositories/{repository_id}/analyze"


def _analysis_url(repository_id: uuid.UUID | str) -> str:
    """URL of the latest-snapshot endpoint for one repository."""
    return f"/api/v1/repositories/{repository_id}/analysis"


# =================================================================== the Celery seam ==


@dataclass
class DispatchRecorder:
    """Stands in for ``app.workers.tasks.dispatch_job``.

    Records every job it was handed instead of talking to a broker, and can be told to
    fail so the "a broker outage must not lose a durable job" path is exercised for real.

    Attributes:
        jobs: One entry per dispatch, as ``(job_id, job_type)``.
        task_id: What the stub reports back as the Celery task id.
        failure: When set, raised instead of dispatching.
        on_dispatch: Optional hook run before recording, for ordering assertions.
    """

    jobs: list[tuple[uuid.UUID, JobType]] = field(default_factory=list)
    task_id: str | None = "celery-task-id-1"
    failure: Exception | None = None
    on_dispatch: Callable[[AnalysisJob], None] | None = None

    @property
    def count(self) -> int:
        """How many times a task was dispatched."""
        return len(self.jobs)

    @property
    def job_ids(self) -> list[uuid.UUID]:
        """The job ids that were dispatched, in order."""
        return [job_id for job_id, _ in self.jobs]

    def __call__(self, job: AnalysisJob, **_: Any) -> str | None:
        """Record (or fail) one dispatch, matching ``dispatch_job``'s signature."""
        if self.on_dispatch is not None:
            self.on_dispatch(job)
        if self.failure is not None:
            raise self.failure
        self.jobs.append((job.id, job.job_type))
        return self.task_id


@pytest.fixture(autouse=True)
def dispatch(monkeypatch: pytest.MonkeyPatch) -> Iterator[DispatchRecorder]:
    """Replace the Celery dispatch with a recorder for every test in this module.

    Autouse so no test can reach a broker by forgetting to ask for the fixture; the
    route, ``get_or_create_job`` and ``JobRepo`` are all the production ones.
    """
    recorder = DispatchRecorder()
    monkeypatch.setattr(analysis_module, "dispatch_job", recorder)
    yield recorder


def _jobs_for(db: Session, repository: Repository) -> list[AnalysisJob]:
    """Every job row belonging to ``repository``, oldest first."""
    return list(
        db.execute(
            select(AnalysisJob)
            .where(AnalysisJob.repository_id == repository.id)
            .order_by(AnalysisJob.queued_at.asc())
        )
        .scalars()
        .all()
    )


# ================================================ POST /repositories/{id}/analyze ==


def test_analyze_accepts_the_request_with_202_and_a_job(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """202 Accepted carrying the ``JobRead`` the caller should follow."""
    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    job = JobRead.model_validate(response.json())
    assert job.job_type is JobType.REPOSITORY_INDEX
    assert job.status is JobStatus.QUEUED
    assert job.repository_id == repository.id
    assert job.pull_request_id is None
    assert job.progress == 0
    assert job.attempt == 0
    assert job.queued_at is not None
    assert job.completed_at is None

    stored = _jobs_for(db_session, repository)
    assert len(stored) == 1
    assert stored[0].id == job.id
    assert dispatch.job_ids == [job.id]


def test_analyze_defaults_to_the_repositorys_default_branch(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """With no App credentials the ref is handed to the worker, which git resolves.

    That is the supported credential-less mode (build-contract section 15): a ``ref``
    is a legal argument to ``GitRepo.checkout``, so an unresolvable branch name is a
    better answer than a 502.
    """
    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    assert response.json()["commit_sha"] == repository.default_branch == "main"


def test_analyze_pins_an_explicit_sha(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """``sha`` wins over everything and is normalised to lower case."""
    response = authed_client.post(
        _analyze_url(repository.id),
        json={"sha": "ABCDEF1234567890ABCDEF1234567890ABCDEF12", "ref": "ignored"},
    )

    assert response.status_code == 202
    assert response.json()["commit_sha"] == "abcdef1234567890abcdef1234567890abcdef12"


def test_analyze_passes_a_named_ref_through(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """A branch name that GitHub cannot be asked about is stored as-is."""
    response = authed_client.post(_analyze_url(repository.id), json={"ref": "release/2026-03"})

    assert response.status_code == 202
    assert response.json()["commit_sha"] == "release/2026-03"


def test_analyze_accepts_an_empty_body(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """The body is optional -- ``POST`` with nothing at all applies the defaults."""
    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    assert response.json()["commit_sha"] == "main"


# ------------------------------------------------------------------- idempotency ----


def test_analyzing_the_same_commit_twice_returns_one_job_and_dispatches_once(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """ADR-0007: the second request is answered by the first request's job.

    This is the property that stops a double-click, a redelivered webhook or two API
    processes racing on the same push from paying for the same analysis twice.
    """
    first = authed_client.post(_analyze_url(repository.id), json={"sha": "a" * 40})
    second = authed_client.post(_analyze_url(repository.id), json={"sha": "a" * 40})

    assert first.status_code == second.status_code == 202
    assert first.json()["id"] == second.json()["id"]

    assert dispatch.count == 1
    assert dispatch.job_ids == [uuid.UUID(first.json()["id"])]

    total = db_session.execute(
        select(func.count(AnalysisJob.id)).where(AnalysisJob.repository_id == repository.id)
    ).scalar_one()
    assert total == 1


def test_idempotency_key_is_the_documented_hash(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """The stored key is reproducible from ``(job_type, repository_id, sha, base)``."""
    response = authed_client.post(_analyze_url(repository.id), json={"sha": "b" * 40})

    assert response.status_code == 202
    stored = _jobs_for(db_session, repository)[0]
    assert stored.idempotency_key == build_idempotency_key(
        JobType.REPOSITORY_INDEX,
        repository.id,
        "b" * 40,
        None,
    )


def test_analyzing_a_different_commit_is_a_different_job(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """Deduplication is per commit, not per repository."""
    first = authed_client.post(_analyze_url(repository.id), json={"sha": "c" * 40})
    second = authed_client.post(_analyze_url(repository.id), json={"sha": "d" * 40})

    assert first.json()["id"] != second.json()["id"]
    assert dispatch.count == 2
    assert len(_jobs_for(db_session, repository)) == 2


def test_force_mints_a_new_job_and_leaves_the_original_on_disk(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """``{"force": true}`` re-runs a commit without mutating the audited original."""
    original = authed_client.post(_analyze_url(repository.id), json={"sha": "e" * 40})
    forced = authed_client.post(
        _analyze_url(repository.id),
        json={"sha": "e" * 40, "force": True},
    )

    assert original.status_code == forced.status_code == 202
    assert original.json()["id"] != forced.json()["id"]
    assert dispatch.count == 2

    rows = _jobs_for(db_session, repository)
    assert len(rows) == 2
    assert {str(row.id) for row in rows} == {original.json()["id"], forced.json()["id"]}
    assert len({row.idempotency_key for row in rows}) == 2
    assert all(row.commit_sha == "e" * 40 for row in rows)


def test_a_completed_job_is_returned_unchanged_and_not_redispatched(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """The answer to "analyse this again" is the answer that already exists."""
    finished = make_analysis_job(
        db_session,
        repository=repository,
        commit_sha="main",
        status=JobStatus.COMPLETED,
        progress=100,
        stage="completed",
    )

    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    body = response.json()
    assert body["id"] == str(finished.id)
    assert body["status"] == JobStatus.COMPLETED.value
    assert body["progress"] == 100
    assert dispatch.count == 0


def test_a_failed_job_is_requeued_and_redispatched(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """Re-asking for a failed analysis *is* the retry: same row, fresh budget."""
    failed = make_analysis_job(
        db_session,
        repository=repository,
        commit_sha="main",
        status=JobStatus.FAILED,
        attempt=3,
        max_attempts=3,
        error="boom",
        stage="parsing",
    )

    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    body = response.json()
    assert body["id"] == str(failed.id)
    assert body["status"] == JobStatus.QUEUED.value
    # The attempt history survives; only the budget is topped up so it can run again.
    assert body["attempt"] == 3
    assert body["max_attempts"] >= 4
    assert dispatch.job_ids == [failed.id]


def test_a_queued_job_is_handed_back_without_a_second_dispatch(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """A job already waiting for a worker must not be enqueued a second time."""
    queued = make_analysis_job(db_session, repository=repository, commit_sha="main")

    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    assert response.json()["id"] == str(queued.id)
    assert dispatch.count == 0


def test_a_job_mid_flight_is_reported_as_being_analysed(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """A worker is already on it, so the honest answer is its current stage."""
    running = make_analysis_job(
        db_session,
        repository=repository,
        commit_sha="main",
        status=JobStatus.PARSING,
        progress=40,
        stage="parsing",
    )

    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    body = response.json()
    assert body["id"] == str(running.id)
    assert body["status"] == JobStatus.PARSING.value
    assert body["stage"] == "parsing"
    assert body["progress"] == 40
    assert dispatch.count == 0


# ----------------------------------------------------------- ordering and outages ----


def test_the_job_row_is_committed_before_the_task_is_dispatched(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """The row must be committed before a worker can be told about it.

    Redis beats a PostgreSQL commit, so a task dispatched first can start, look for its
    own job row, not find it, and leave the job queued forever. The ordering is asserted
    by interleaving two observations on one timeline: the session's ``after_commit``
    event, and the dispatch itself. Reversing the two lines in the route flips the
    timeline and fails this test.

    Durability cannot be observed from another connection here -- the harness runs each
    test inside an outer transaction, so a route's ``commit()`` releases a SAVEPOINT
    rather than writing through -- which is precisely why the *ordering* is what is
    checked, and why the check also confirms the job is a persistent, flushed row by
    the time it is handed to the broker.
    """
    from sqlalchemy import event, inspect

    timeline: list[str] = []

    def _record_commit(_session: Session) -> None:
        timeline.append("commit")

    def _record_dispatch(job: AnalysisJob) -> None:
        state = inspect(job)
        assert state.persistent, "the job was dispatched before it was flushed"
        assert not db_session.new, "the session still had pending inserts at dispatch"
        timeline.append("dispatch")

    event.listen(db_session, "after_commit", _record_commit)
    dispatch.on_dispatch = _record_dispatch
    try:
        response = authed_client.post(_analyze_url(repository.id))
    finally:
        event.remove(db_session, "after_commit", _record_commit)

    assert response.status_code == 202
    assert "dispatch" in timeline, timeline
    # Exactly one dispatch, and the event immediately before it is a commit. (More than
    # one commit is expected: `_insert_job` wraps its INSERT in a SAVEPOINT so a lost
    # race can be re-selected, and `enqueue_job` commits again to store the task id.)
    assert timeline.count("dispatch") == 1, timeline
    dispatched_at = timeline.index("dispatch")
    assert dispatched_at > 0, timeline
    assert timeline[dispatched_at - 1] == "commit", timeline


def test_a_broker_outage_still_answers_202(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """The job is recorded, so reporting a failure would be a lie; the reaper retries."""
    dispatch.failure = RuntimeError("redis is down")

    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == JobStatus.QUEUED.value

    stored = _jobs_for(db_session, repository)
    assert len(stored) == 1
    assert stored[0].id == uuid.UUID(body["id"])
    assert stored[0].celery_task_id is None


def test_the_celery_task_id_is_written_back(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """A successful dispatch records the broker id so the job can be traced to a task."""
    dispatch.task_id = "task-42"

    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 202
    stored = _jobs_for(db_session, repository)[0]
    assert stored.celery_task_id == "task-42"


# ----------------------------------------------------------------- refusals ----


def test_analyze_refuses_a_disconnected_repository(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """409 naming the switch to flip, and nothing is queued."""
    repository.is_active = False
    db_session.flush()

    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "repository_inactive"
    assert error["details"]["repository_id"] == str(repository.id)
    assert dispatch.count == 0
    assert _jobs_for(db_session, repository) == []


def test_analyze_refuses_a_repository_with_analysis_disabled(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """The manual path honours the same switch the webhook path does."""
    repository.analysis_enabled = False
    db_session.flush()

    response = authed_client.post(_analyze_url(repository.id))

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "analysis_disabled"
    assert error["details"]["repository_id"] == str(repository.id)
    assert dispatch.count == 0


def test_analyze_rejects_a_sha_that_is_not_a_commit_id(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """Seven characters is long enough for the schema but must still be hexadecimal."""
    response = authed_client.post(_analyze_url(repository.id), json={"sha": "zzzzzzz"})

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"]["sha"] == "zzzzzzz"
    assert dispatch.count == 0
    assert _jobs_for(db_session, repository) == []


def test_analyze_rejects_a_ref_too_long_to_store(
    authed_client: TestClient,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """``analysis_jobs.commit_sha`` is 40 characters wide; a longer ref is refused."""
    long_ref = "release/" + "x" * MAX_COMMIT_SHA_LENGTH

    response = authed_client.post(_analyze_url(repository.id), json={"ref": long_ref})

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"]["ref"] == long_ref
    assert error["details"]["max_length"] == MAX_COMMIT_SHA_LENGTH
    assert dispatch.count == 0


def test_analyze_rejects_a_sha_shorter_than_the_schema_allows(
    authed_client: TestClient,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """Six characters never reaches the route -- the request model rejects it."""
    response = authed_client.post(_analyze_url(repository.id), json={"sha": "abc123"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert dispatch.count == 0


def test_analyze_requires_authentication(
    client: TestClient,
    repository: Repository,
    dispatch: DispatchRecorder,
) -> None:
    """Queueing work on someone else's budget needs a credential."""
    response = client.post(_analyze_url(repository.id))

    assert response.status_code == 401
    assert dispatch.count == 0


# ================================================= GET /repositories/{id}/analysis ==


def test_latest_analysis_is_404_before_anything_is_indexed(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """A real absence: there is no snapshot to describe, and the client should analyse."""
    response = authed_client.get(_analysis_url(repository.id))

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_indexed"
    assert error["details"]["resource"] == "RepositoryVersion"
    assert error["details"]["repository_id"] == str(repository.id)
    assert repository.full_name in error["message"]


def test_latest_analysis_returns_the_indexed_snapshot(
    authed_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
) -> None:
    """The version every read-only view is served from."""
    response = authed_client.get(_analysis_url(repository.id))

    assert response.status_code == 200
    version = RepositoryVersionRead.model_validate(response.json())
    assert version.id == repository_version.id
    assert version.repository_id == repository.id
    assert version.commit_sha == repository_version.commit_sha
    assert version.status is RepositoryVersionStatus.INDEXED


def test_latest_analysis_ignores_a_running_or_failed_index(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """ "Completed" is strict: a half-finished index never masquerades as the snapshot."""
    make_repository_version(
        db_session,
        repository=repository,
        status=RepositoryVersionStatus.INDEXING,
    )
    make_repository_version(
        db_session,
        repository=repository,
        status=RepositoryVersionStatus.FAILED,
        error="clone failed",
    )

    response = authed_client.get(_analysis_url(repository.id))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_indexed"


def test_latest_analysis_prefers_the_newest_indexed_version(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
) -> None:
    """Two finished indexes: the newer one is the current snapshot."""
    from datetime import UTC, datetime, timedelta

    older = datetime.now(UTC) - timedelta(days=2)
    repository_version.indexed_at = older
    db_session.flush()
    newest = make_repository_version(
        db_session,
        repository=repository,
        indexed_at=datetime.now(UTC),
        is_baseline=False,
    )

    response = authed_client.get(_analysis_url(repository.id))

    assert response.status_code == 200
    assert response.json()["id"] == str(newest.id)


def test_latest_analysis_requires_authentication(
    client: TestClient,
    repository: Repository,
) -> None:
    """Snapshot metadata is tenant data, not public."""
    response = client.get(_analysis_url(repository.id))

    assert response.status_code == 401


# ==================================================================== tenancy ==


def test_another_organization_cannot_queue_an_analysis(
    other_org_client: TestClient,
    db_session: Session,
    repository: Repository,
    other_org_user: User,
    dispatch: DispatchRecorder,
) -> None:
    """A foreign repository id is 404 -- and, critically, queues no work at all."""
    response = other_org_client.post(_analyze_url(repository.id))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert dispatch.count == 0
    assert _jobs_for(db_session, repository) == []


def test_another_organization_cannot_read_the_snapshot(
    other_org_client: TestClient,
    repository: Repository,
    repository_version: RepositoryVersion,
) -> None:
    """An indexed repository of another tenant is reported as absent, not forbidden."""
    response = other_org_client.get(_analysis_url(repository.id))

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "Repository"
    # Not `not_indexed`: the tenant filter must fire before the snapshot lookup, or the
    # two codes would tell an attacker whether a foreign repository has been indexed.
    assert error["code"] != "not_indexed"


@pytest.mark.parametrize(
    ("method", "suffix"),
    [("POST", "/analyze"), ("GET", "/analysis")],
)
def test_a_foreign_id_looks_exactly_like_an_absent_one(
    other_org_client: TestClient,
    repository: Repository,
    method: str,
    suffix: str,
) -> None:
    """Same status, same code, same message -- only the echoed id differs."""
    absent_id = uuid.uuid4()
    base = f"/api/v1/repositories/{{}}{suffix}"

    foreign = other_org_client.request(method, base.format(repository.id))
    absent = other_org_client.request(method, base.format(absent_id))

    assert foreign.status_code == absent.status_code == 404
    foreign_error = foreign.json()["error"]
    absent_error = absent.json()["error"]
    assert foreign_error["code"] == absent_error["code"]
    assert foreign_error["message"] == absent_error["message"]
    assert foreign_error["details"]["resource"] == absent_error["details"]["resource"]
    assert foreign_error["details"]["id"] == str(repository.id)
    assert absent_error["details"]["id"] == str(absent_id)
