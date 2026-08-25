"""Pull-request listing, detail, re-analysis, risk and findings.

Four properties here matter more than the happy paths, and each is a real bug class that
a passing "it returns 200" test would hide.

**Re-analysis is idempotent on ``(job_type, repository, head_sha, base_sha)``.** Asking
twice for the same commits must return the *same* job row, not mint a second one that
posts the same comments to the same pull request again and bills a second LLM run
(ADR-0007). Note what idempotency does *not* mean here: a job still short of a terminal
state is deliberately re-dispatched, because the first dispatch may have been lost to a
broker outage while the row survived. What must never happen is a **second job row**, or
a re-dispatch of a job that already finished.

**Risk is never fabricated.** ``GET /pull-requests/{id}/risk`` answers 404 when the pull
request has never been analysed. A zeroed ``RiskBreakdown`` would render in the dashboard
as "this pull request is safe", which is precisely the claim an un-analysed pull request
cannot support. The test below asserts the 404 *and* that no score of any kind reaches
the body.

**The confidence gate is the same one GitHub sees.** ``GET .../findings`` defaults
``min_confidence`` to ``FINDING_CONFIDENCE_THRESHOLD`` (0.70) -- stage 1 of ADR-0009's
publishing filter -- so a low-confidence finding is absent by default and present only
when the caller explicitly lowers the floor.

**Tenancy.** Every route is driven once from a second organization's client and must
answer 404 -- never 403, never 200.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.pull_requests import DEFAULT_FINDING_LIMIT, MAX_FINDING_LIMIT
from app.core.config import settings
from app.models import AnalysisJob, PullRequest, Repository
from app.models.enums import (
    AnalysisStatus,
    FindingCategory,
    FindingStatus,
    JobStatus,
    JobType,
    PullRequestStatus,
    Severity,
)
from app.schemas.analysis import JobRead, PRAnalysisRead
from app.schemas.common import Page
from app.schemas.finding import FindingRead
from app.schemas.pull_request import PullRequestDetail, PullRequestRead
from tests import factories

API = "/api/v1"

#: A syntactically valid UUID that is guaranteed not to name any row.
ABSENT_ID = "00000000-0000-4000-8000-000000000000"


def _list_url(repository: Repository) -> str:
    """URL of one repository's pull-request page."""
    return f"{API}/repositories/{repository.id}/pull-requests"


def _pr_url(pull_request: PullRequest, suffix: str = "") -> str:
    """URL of one pull request, optionally with a sub-resource suffix."""
    return f"{API}/pull-requests/{pull_request.id}{suffix}"


@pytest.fixture()
def dispatches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every Celery dispatch instead of talking to the broker.

    ``analyze_pull_request`` imports ``dispatch_job`` *inside* the handler, so patching
    the attribute on ``app.workers.tasks`` is what the route actually resolves at call
    time.

    Returns:
        A list that receives the id of each dispatched job, in order.
    """
    from app.workers import tasks as tasks_module

    sent: list[str] = []

    def _dispatch(job: AnalysisJob, **_: Any) -> str:
        sent.append(str(job.id))
        return f"celery-task-{len(sent)}"

    monkeypatch.setattr(tasks_module, "dispatch_job", _dispatch)
    return sent


def _jobs_for(db: Session, pull_request: PullRequest) -> list[AnalysisJob]:
    """Every analysis job recorded against a pull request, oldest first."""
    statement = (
        select(AnalysisJob)
        .where(AnalysisJob.pull_request_id == pull_request.id)
        .order_by(AnalysisJob.queued_at.asc())
    )
    return list(db.execute(statement).scalars().all())


# ==================================================================== list ==


def test_list_returns_the_repositorys_pull_requests(
    authed_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
) -> None:
    """The list endpoint answers a ``Page[PullRequestRead]`` of the repository's PRs."""
    response = authed_client.get(_list_url(repository))

    assert response.status_code == 200
    page = Page[PullRequestRead].model_validate(response.json())
    assert page.total == 1
    assert page.page == 1
    assert page.page_size == 20
    assert page.pages == 1
    assert [item.id for item in page.items] == [pull_request.id]
    assert page.items[0].number == pull_request.number
    assert page.items[0].head_sha == pull_request.head_sha


def test_list_paginates_without_repeating_or_dropping_a_row(
    authed_client: TestClient,
    repository: Repository,
    db_session: Session,
) -> None:
    """Two pages of size two cover three pull requests exactly once each."""
    for number in (201, 202, 203):
        factories.make_pull_request(db_session, repository=repository, number=number)

    first = authed_client.get(_list_url(repository), params={"page": 1, "page_size": 2})
    second = authed_client.get(_list_url(repository), params={"page": 2, "page_size": 2})

    assert first.status_code == 200
    assert second.status_code == 200
    page_one = Page[PullRequestRead].model_validate(first.json())
    page_two = Page[PullRequestRead].model_validate(second.json())

    assert (page_one.total, page_one.pages, page_one.page_size) == (3, 2, 2)
    assert len(page_one.items) == 2
    assert len(page_two.items) == 1
    seen = [item.id for item in [*page_one.items, *page_two.items]]
    assert len(set(seen)) == 3


def test_list_rejects_an_over_large_page_size(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """``page_size`` is capped at 100, so 101 is a validation error, not a huge page."""
    response = authed_client.get(_list_url(repository), params={"page_size": 101})

    assert response.status_code == 422


def test_list_filters_by_pull_request_status(
    authed_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
    db_session: Session,
) -> None:
    """``?status=merged`` returns only merged pull requests."""
    merged = factories.make_pull_request(
        db_session,
        repository=repository,
        number=310,
        status=PullRequestStatus.MERGED,
    )

    response = authed_client.get(_list_url(repository), params={"status": "merged"})

    assert response.status_code == 200
    page = Page[PullRequestRead].model_validate(response.json())
    assert [item.id for item in page.items] == [merged.id]
    assert pull_request.id not in {item.id for item in page.items}


def test_list_denormalises_the_risk_columns_from_the_newest_analysis(
    authed_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
    pr_analysis: Any,
) -> None:
    """A list row carries risk without a second request, which is why the column exists."""
    response = authed_client.get(_list_url(repository))

    page = Page[PullRequestRead].model_validate(response.json())
    row = page.items[0]
    assert row.risk_score == pytest.approx(pr_analysis.risk_score)
    assert row.risk_level is pr_analysis.risk_level
    assert row.analysis_status is AnalysisStatus.COMPLETED


def test_list_leaves_the_risk_columns_empty_for_an_unanalysed_pull_request(
    authed_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
) -> None:
    """No analysis means no score -- not a zero, which would read as "safe"."""
    response = authed_client.get(_list_url(repository))

    row = Page[PullRequestRead].model_validate(response.json()).items[0]
    assert row.risk_score is None
    assert row.risk_level is None
    assert row.analysis_status is None
    assert row.findings_count == 0


def test_list_of_another_organizations_repository_is_404(
    other_org_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
) -> None:
    """A foreign tenant cannot enumerate a repository's pull requests by guessing its id."""
    response = other_org_client.get(_list_url(repository))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_list_requires_authentication(client: TestClient, repository: Repository) -> None:
    """An anonymous caller is refused before any tenant lookup happens."""
    response = client.get(_list_url(repository))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_missing"


# ================================================================== detail ==


def test_detail_returns_the_pull_request_with_its_newest_analysis(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
) -> None:
    """``GET /pull-requests/{id}`` answers a ``PullRequestDetail`` with the analysis."""
    response = authed_client.get(_pr_url(pull_request))

    assert response.status_code == 200
    detail = PullRequestDetail.model_validate(response.json())
    assert detail.id == pull_request.id
    assert detail.latest_analysis is not None
    assert detail.latest_analysis.id == pr_analysis.id
    assert detail.risk_score == pytest.approx(pr_analysis.risk_score)
    assert detail.changed_files == []


def test_detail_findings_use_the_default_confidence_gate(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """The detail view shows the set the pull-request comment would show, and no more."""
    confident = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        confidence=0.91,
        title="Confident breaking change",
    )
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        confidence=0.20,
        title="Speculative lint nit",
    )

    detail = PullRequestDetail.model_validate(authed_client.get(_pr_url(pull_request)).json())

    assert [finding.id for finding in detail.findings] == [confident.id]


def test_detail_of_another_organizations_pull_request_is_404(
    other_org_client: TestClient,
    pull_request: PullRequest,
) -> None:
    """A pull request in another tenant is reported exactly as an absent one."""
    response = other_org_client.get(_pr_url(pull_request))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_detail_of_an_absent_pull_request_matches_a_foreign_one(
    authed_client: TestClient,
    other_org_client: TestClient,
    pull_request: PullRequest,
) -> None:
    """404-not-403: the two bodies differ only in the id the caller themselves sent."""
    absent = authed_client.get(f"{API}/pull-requests/{ABSENT_ID}")
    foreign = other_org_client.get(_pr_url(pull_request))

    assert absent.status_code == foreign.status_code == 404
    absent_error = absent.json()["error"]
    foreign_error = foreign.json()["error"]
    assert absent_error["code"] == foreign_error["code"]
    assert absent_error["message"] == foreign_error["message"]
    assert absent_error["details"]["resource"] == foreign_error["details"]["resource"]


# ================================================================= analyze ==


def test_analyze_answers_202_with_a_queued_job(
    authed_client: TestClient,
    pull_request: PullRequest,
    dispatches: list[str],
    db_session: Session,
) -> None:
    """A re-analysis request is accepted, persisted and dispatched -- not run inline."""
    response = authed_client.post(_pr_url(pull_request, "/analyze"))

    assert response.status_code == 202
    job = JobRead.model_validate(response.json())
    assert job.job_type is JobType.PULL_REQUEST_ANALYSIS
    assert job.status is JobStatus.QUEUED
    assert job.commit_sha == pull_request.head_sha
    assert job.pull_request_id == pull_request.id

    rows = _jobs_for(db_session, pull_request)
    assert [row.id for row in rows] == [job.id]
    assert rows[0].base_sha == pull_request.base_sha
    assert dispatches == [str(job.id)]


def test_analyze_twice_returns_the_same_job_and_creates_no_second_row(
    authed_client: TestClient,
    pull_request: PullRequest,
    dispatches: list[str],
    db_session: Session,
) -> None:
    """Idempotency on ``(repository, head_sha, base_sha)``: one job row, one analysis.

    The second call re-dispatches that same row on purpose -- a queued job may have lost
    its dispatch to a broker outage, and the reaper would otherwise be the only recovery.
    What is forbidden is a *second job*, which would post the same comments twice and
    bill a second LLM run.
    """
    first = authed_client.post(_pr_url(pull_request, "/analyze"))
    second = authed_client.post(_pr_url(pull_request, "/analyze"))

    assert first.status_code == second.status_code == 202
    assert first.json()["id"] == second.json()["id"]
    assert len(_jobs_for(db_session, pull_request)) == 1
    assert set(dispatches) == {first.json()["id"]}


def test_analyze_does_not_redispatch_a_finished_job(
    authed_client: TestClient,
    pull_request: PullRequest,
    dispatches: list[str],
    db_session: Session,
) -> None:
    """A completed analysis is never re-run implicitly; that needs an explicit force."""
    first = authed_client.post(_pr_url(pull_request, "/analyze"))
    job = _jobs_for(db_session, pull_request)[0]
    job.status = JobStatus.COMPLETED
    db_session.flush()
    dispatches.clear()

    second = authed_client.post(_pr_url(pull_request, "/analyze"))

    assert second.status_code == 202
    assert second.json()["id"] == first.json()["id"]
    assert dispatches == []
    assert len(_jobs_for(db_session, pull_request)) == 1


def test_analyze_with_force_mints_a_distinct_job(
    authed_client: TestClient,
    pull_request: PullRequest,
    dispatches: list[str],
    db_session: Session,
) -> None:
    """``force`` re-runs the analysis without mutating the audited original."""
    first = authed_client.post(_pr_url(pull_request, "/analyze"))
    forced = authed_client.post(_pr_url(pull_request, "/analyze"), json={"force": True})

    assert forced.status_code == 202
    assert forced.json()["id"] != first.json()["id"]
    rows = _jobs_for(db_session, pull_request)
    assert len(rows) == 2
    assert len({row.idempotency_key for row in rows}) == 2


def test_analyze_accepts_a_prefix_of_the_head_sha(
    authed_client: TestClient,
    pull_request: PullRequest,
    dispatches: list[str],
) -> None:
    """A short sha naming the head is honoured, because that is what ``git log`` prints."""
    response = authed_client.post(
        _pr_url(pull_request, "/analyze"),
        json={"sha": pull_request.head_sha[:10]},
    )

    assert response.status_code == 202
    assert response.json()["commit_sha"] == pull_request.head_sha


def test_analyze_rejects_a_sha_that_is_not_the_head(
    authed_client: TestClient,
    pull_request: PullRequest,
    dispatches: list[str],
    db_session: Session,
) -> None:
    """Analysing a commit that is not on the PR would review code nobody asked about."""
    response = authed_client.post(_pr_url(pull_request, "/analyze"), json={"sha": "f" * 40})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    assert _jobs_for(db_session, pull_request) == []
    assert dispatches == []


def test_analyze_rejects_a_ref_that_is_not_the_head_ref(
    authed_client: TestClient,
    pull_request: PullRequest,
    dispatches: list[str],
) -> None:
    """``ref`` is rejected rather than silently ignored."""
    response = authed_client.post(_pr_url(pull_request, "/analyze"), json={"ref": "main"})

    assert response.status_code == 422
    assert response.json()["error"]["details"]["head_ref"] == pull_request.head_ref


def test_analyze_conflicts_when_analysis_is_disabled(
    authed_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
    dispatches: list[str],
    db_session: Session,
) -> None:
    """A repository with analysis switched off answers 409, matching the webhook path."""
    repository.analysis_enabled = False
    db_session.flush()

    response = authed_client.post(_pr_url(pull_request, "/analyze"))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"
    assert _jobs_for(db_session, pull_request) == []
    assert dispatches == []


def test_analyze_conflicts_when_the_repository_is_disconnected(
    authed_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
    dispatches: list[str],
    db_session: Session,
) -> None:
    """A deactivated repository cannot be analysed either."""
    repository.is_active = False
    db_session.flush()

    response = authed_client.post(_pr_url(pull_request, "/analyze"))

    assert response.status_code == 409
    assert dispatches == []


def test_analyze_of_another_organizations_pull_request_queues_nothing(
    other_org_client: TestClient,
    pull_request: PullRequest,
    dispatches: list[str],
    db_session: Session,
) -> None:
    """A foreign tenant cannot spend another organization's analysis budget."""
    response = other_org_client.post(_pr_url(pull_request, "/analyze"))

    assert response.status_code == 404
    assert _jobs_for(db_session, pull_request) == []
    assert dispatches == []


# ==================================================================== risk ==


def test_risk_is_404_before_the_pull_request_has_been_analysed(
    authed_client: TestClient,
    pull_request: PullRequest,
) -> None:
    """No zeroed score is invented: a total of 0 renders as "safe", which is a lie here."""
    response = authed_client.get(_pr_url(pull_request, "/risk"))

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "PRAnalysis"
    assert "risk_score" not in response.text
    assert "risk_level" not in response.text


def test_risk_returns_the_newest_analysis(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
) -> None:
    """Once analysed, the endpoint answers the full ``PRAnalysisRead``."""
    response = authed_client.get(_pr_url(pull_request, "/risk"))

    assert response.status_code == 200
    analysis = PRAnalysisRead.model_validate(response.json())
    assert analysis.id == pr_analysis.id
    assert analysis.status is AnalysisStatus.COMPLETED
    assert analysis.risk_score == pytest.approx(pr_analysis.risk_score)
    assert analysis.risk_level is pr_analysis.risk_level
    assert analysis.head_sha == pull_request.head_sha


def test_risk_reports_an_analysis_that_is_still_running(
    authed_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
    db_session: Session,
) -> None:
    """ "We are working on it" is a different answer from "we have nothing"."""
    factories.make_pr_analysis(
        db_session,
        pull_request=pull_request,
        repository=repository,
        status=AnalysisStatus.RUNNING,
        risk_score=None,
        risk_level=None,
        completed_at=None,
    )

    response = authed_client.get(_pr_url(pull_request, "/risk"))

    assert response.status_code == 200
    analysis = PRAnalysisRead.model_validate(response.json())
    assert analysis.status is AnalysisStatus.RUNNING
    assert analysis.risk_score is None


def test_risk_counts_only_published_findings_in_its_summary(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """``findings_summary`` mirrors the check-run conclusion, which counts published only."""
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        severity=Severity.CRITICAL,
        status=FindingStatus.PUBLISHED,
    )
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        severity=Severity.LOW,
        status=FindingStatus.SUPPRESSED,
    )

    analysis = PRAnalysisRead.model_validate(
        authed_client.get(_pr_url(pull_request, "/risk")).json()
    )

    assert analysis.findings_summary.get("critical") == 1
    assert "low" not in analysis.findings_summary


def test_risk_of_another_organizations_pull_request_is_404(
    other_org_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
) -> None:
    """The risk score of another tenant's pull request is not reachable by id."""
    response = other_org_client.get(_pr_url(pull_request, "/risk"))

    assert response.status_code == 404
    assert "risk_score" not in response.text


# ================================================================ findings ==


def test_findings_default_excludes_a_low_confidence_finding(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """The default view is stage 1 of the ADR-0009 gate: ``FINDING_CONFIDENCE_THRESHOLD``."""
    assert settings.finding_confidence_threshold == pytest.approx(0.70)
    confident = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        confidence=0.88,
        title="Above the gate",
    )
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        confidence=0.55,
        title="Below the gate",
    )

    response = authed_client.get(_pr_url(pull_request, "/findings"))

    assert response.status_code == 200
    findings = [FindingRead.model_validate(item) for item in response.json()]
    assert [finding.id for finding in findings] == [confident.id]


def test_findings_include_the_suppressed_tail_when_the_gate_is_lowered(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """``min_confidence=0`` shows what the filter dropped -- how precision is measured."""
    confident = factories.make_finding(db_session, pr_analysis=pr_analysis, confidence=0.88)
    speculative = factories.make_finding(db_session, pr_analysis=pr_analysis, confidence=0.55)

    response = authed_client.get(
        _pr_url(pull_request, "/findings"),
        params={"min_confidence": 0.0},
    )

    assert response.status_code == 200
    returned = {item["id"] for item in response.json()}
    assert returned == {str(confident.id), str(speculative.id)}


def test_findings_confidence_floor_is_inclusive(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """A finding sitting exactly on the threshold is published, not dropped."""
    on_the_line = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        confidence=settings.finding_confidence_threshold,
    )

    response = authed_client.get(_pr_url(pull_request, "/findings"))

    assert [item["id"] for item in response.json()] == [str(on_the_line.id)]


def test_findings_severity_filter_is_a_minimum_not_an_exact_match(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """``severity=high`` returns high *and* critical, as the parameter documents."""
    critical = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        severity=Severity.CRITICAL,
        confidence=0.9,
    )
    high = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        severity=Severity.HIGH,
        confidence=0.9,
    )
    medium = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        severity=Severity.MEDIUM,
        confidence=0.9,
    )

    response = authed_client.get(_pr_url(pull_request, "/findings"), params={"severity": "high"})

    returned = [item["id"] for item in response.json()]
    assert set(returned) == {str(critical.id), str(high.id)}
    assert str(medium.id) not in returned
    assert returned[0] == str(critical.id), "most severe first"


def test_findings_category_filter_restricts_to_one_kind(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """``category`` is an exact match on one ``FindingCategory``."""
    security = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        category=FindingCategory.SECURITY,
        confidence=0.9,
    )
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        category=FindingCategory.MISSING_TEST,
        confidence=0.9,
    )

    response = authed_client.get(
        _pr_url(pull_request, "/findings"),
        params={"category": "security"},
    )

    assert [item["id"] for item in response.json()] == [str(security.id)]


def test_findings_status_filter_restricts_to_one_publication_state(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """``status=suppressed`` is how a reviewer inspects what the filter withheld."""
    suppressed = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        status=FindingStatus.SUPPRESSED,
        confidence=0.9,
    )
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        status=FindingStatus.PUBLISHED,
        confidence=0.9,
    )

    response = authed_client.get(
        _pr_url(pull_request, "/findings"),
        params={"status": "suppressed"},
    )

    assert [item["id"] for item in response.json()] == [str(suppressed.id)]


def test_findings_limit_truncates_the_least_severe(
    authed_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """Rows arrive severity-first, so ``limit`` drops the tail, not a random slice."""
    critical = factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        severity=Severity.CRITICAL,
        confidence=0.9,
    )
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        severity=Severity.LOW,
        confidence=0.9,
    )

    response = authed_client.get(_pr_url(pull_request, "/findings"), params={"limit": 1})

    assert [item["id"] for item in response.json()] == [str(critical.id)]


def test_findings_reject_out_of_range_query_parameters(
    authed_client: TestClient,
    pull_request: PullRequest,
) -> None:
    """The bounds on ``min_confidence`` and ``limit`` are enforced, not assumed."""
    too_confident = authed_client.get(
        _pr_url(pull_request, "/findings"),
        params={"min_confidence": 1.5},
    )
    too_many = authed_client.get(
        _pr_url(pull_request, "/findings"),
        params={"limit": MAX_FINDING_LIMIT + 1},
    )
    too_few = authed_client.get(_pr_url(pull_request, "/findings"), params={"limit": 0})

    assert too_confident.status_code == 422
    assert too_many.status_code == 422
    assert too_few.status_code == 422


def test_findings_come_only_from_the_newest_analysis(
    authed_client: TestClient,
    repository: Repository,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """A superseded head commit's findings describe code no longer in the pull request."""
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        confidence=0.95,
        title="From the superseded commit",
    )
    # ``latest_for_pr`` orders by ``created_at``, and PostgreSQL's ``now()`` is the
    # transaction clock -- two rows written in one test would otherwise tie.
    pr_analysis.created_at = datetime.now(UTC) - timedelta(hours=2)
    db_session.flush()
    newer = factories.make_pr_analysis(
        db_session,
        pull_request=pull_request,
        repository=repository,
        head_sha=factories.fake_sha(),
    )
    current = factories.make_finding(
        db_session,
        pr_analysis=newer,
        confidence=0.95,
        title="From the current commit",
    )

    response = authed_client.get(_pr_url(pull_request, "/findings"))

    assert [item["id"] for item in response.json()] == [str(current.id)]


def test_findings_of_an_unanalysed_pull_request_are_an_empty_list(
    authed_client: TestClient,
    pull_request: PullRequest,
) -> None:
    """No analysis means no findings -- 200 with ``[]``, not a 404 and not a 500."""
    response = authed_client.get(_pr_url(pull_request, "/findings"))

    assert response.status_code == 200
    assert response.json() == []


def test_findings_defaults_are_the_documented_constants(
    authed_client: TestClient,
) -> None:
    """The OpenAPI defaults match the constants the docs quote."""
    schema = authed_client.get("/openapi.json").json()
    path = "/api/v1/pull-requests/{pull_request_id}/findings"
    parameters = schema["paths"][path]["get"]["parameters"]
    limit = next(item for item in parameters if item["name"] == "limit")
    confidence = next(item for item in parameters if item["name"] == "min_confidence")

    assert limit["schema"]["default"] == DEFAULT_FINDING_LIMIT
    assert confidence["schema"]["default"] == pytest.approx(settings.finding_confidence_threshold)


def test_findings_of_another_organizations_pull_request_are_404(
    other_org_client: TestClient,
    pull_request: PullRequest,
    pr_analysis: Any,
    db_session: Session,
) -> None:
    """Findings quote file paths and code; a foreign tenant must never see them."""
    factories.make_finding(
        db_session,
        pr_analysis=pr_analysis,
        confidence=0.95,
        file_path="src/payments/secret_service.py",
    )

    response = other_org_client.get(_pr_url(pull_request, "/findings"))

    assert response.status_code == 404
    assert "secret_service" not in response.text
