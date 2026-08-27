"""Pull-request routes: listing, detail, re-analysis, risk and findings.

Five endpoints, all tenant-scoped through :mod:`app.api.deps` (build-contract section 5)::

    GET  /repositories/{repository_id}/pull-requests   Page[PullRequestRead]
    GET  /pull-requests/{pull_request_id}              PullRequestDetail
    POST /pull-requests/{pull_request_id}/analyze      JobRead, 202
    GET  /pull-requests/{pull_request_id}/risk         PRAnalysisRead
    GET  /pull-requests/{pull_request_id}/findings     list[FindingRead]

**Nothing here analyses anything.** ``POST .../analyze`` creates (or finds) a job with
:func:`app.workers.idempotency.get_or_create_job`, **commits**, and only then dispatches
the Celery task -- Redis is faster than a PostgreSQL commit, so a task enqueued first can
start, fail to find its own job row, and leave a job queued forever (ADR-0007).

**The confidence gate is the same one GitHub sees.** ``GET .../findings`` defaults
``min_confidence`` to ``settings.finding_confidence_threshold`` (0.70), which is stage 1
of ADR-0009's publishing filter, so the dashboard shows the set the pull-request comment
would show. Lower it to inspect what the filter dropped; every suppressed finding is
still on disk with its reason.

**Risk is never fabricated.** ``GET .../risk`` answers 404 when the pull request has no
``pr_analyses`` row. A zeroed :class:`~app.schemas.analysis.RiskBreakdown` would render as
"this pull request is safe", which is the one thing an un-analysed pull request is not.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Annotated, Any, Final

from fastapi import APIRouter, Query, status

from app.api.deps import CurrentUser, PaginationDep, PRDep, RepoDep, SessionDep
from app.core.config import settings
from app.core.errors import ConflictError, ExternalServiceError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.models.enums import (
    ChangeType,
    FindingCategory,
    FindingStatus,
    JobType,
    PullRequestStatus,
    Severity,
)
from app.repositories import (
    FileRepo,
    FindingRepo,
    PRAnalysisRepo,
    PullRequestRepo,
    VersionRepo,
)
from app.schemas.analysis import AnalyzeRequest, JobRead, PRAnalysisRead
from app.schemas.common import Page
from app.schemas.finding import FindingRead
from app.schemas.pull_request import ChangedFileRead, PullRequestDetail, PullRequestRead

if TYPE_CHECKING:  # pragma: no cover - typing only
    import uuid

    from sqlalchemy.orm import Session

    from app.models.finding import Finding
    from app.models.pr_analysis import PRAnalysis
    from app.models.pull_request import PullRequest
    from app.models.repository import Repository

__all__ = ["DEFAULT_FINDING_LIMIT", "MAX_FINDING_LIMIT", "router"]

logger = get_logger(__name__)

router = APIRouter()

#: Findings returned by ``GET /pull-requests/{id}/findings`` when no ``limit`` is given.
#: Comfortably above ``settings.max_inline_comments`` (15) so the dashboard sees the
#: suppressed tail as well, and bounded so one pathological analysis cannot return a
#: multi-megabyte page.
DEFAULT_FINDING_LIMIT: Final[int] = 200

#: Hard cap on ``?limit=`` for the findings endpoint.
MAX_FINDING_LIMIT: Final[int] = 500

_PR_NOT_FOUND: Final[dict[int | str, dict[str, Any]]] = {
    404: {"description": "No such pull request, or it belongs to another organization."}
}
_REPO_NOT_FOUND: Final[dict[int | str, dict[str, Any]]] = {
    404: {"description": "No such repository, or it belongs to another organization."}
}


# ================================================================== assembly helpers ==
#
# The helpers below reconstruct API shapes from persisted rows. They are private to this
# module on purpose: none of them belongs to the HTTP layer, and each is recorded in this
# build's hand-off as work that wants a home in ``app/services/analysis``.


def _normalise_signals(raw: Any) -> dict[str, Any]:
    """Adapt a persisted ``pr_analyses.signals`` blob to :class:`SignalsRead`.

    ``app.services.analysis.signals.AnalysisSignals.tools_skipped`` is a
    ``{tool: reason}`` mapping, while ``app.schemas.analysis.SignalsRead.tools_skipped``
    is declared ``list[str]`` -- validating the real payload therefore raises. Until the
    two agree, the mapping is split here: the tool names satisfy the declared field and
    the reasons are preserved under ``tools_skipped_reasons``, which survives because
    ``SignalsRead`` is ``extra="allow"``.

    Args:
        raw: The JSONB payload from ``pr_analyses.signals``.

    Returns:
        A payload :class:`~app.schemas.analysis.SignalsRead` accepts.
    """
    payload: dict[str, Any] = dict(raw or {})
    skipped = payload.get("tools_skipped")
    if isinstance(skipped, Mapping):
        payload["tools_skipped"] = sorted(str(tool) for tool in skipped)
        payload.setdefault(
            "tools_skipped_reasons",
            {str(tool): str(reason) for tool, reason in skipped.items()},
        )
    return payload


def _analysis_read(db: Session, analysis: PRAnalysis) -> PRAnalysisRead:
    """Build the API view of one analysis, including its published-severity histogram.

    ``findings_summary`` is not a column: it is counted from ``findings`` restricted to
    ``status=published``, which is what the check-run conclusion and the pull-request
    summary header report.

    Args:
        db: Request-scoped session.
        analysis: The ``pr_analyses`` row.

    Returns:
        A fully populated :class:`~app.schemas.analysis.PRAnalysisRead`.
    """
    payload: dict[str, Any] = {
        field: getattr(analysis, field)
        for field in PRAnalysisRead.model_fields
        if hasattr(analysis, field)
    }
    payload["signals"] = _normalise_signals(analysis.signals)
    payload["findings_summary"] = FindingRepo(db).counts_by_severity_for_status(
        analysis.id,
        FindingStatus.PUBLISHED,
    )
    return PRAnalysisRead.model_validate(payload)


def _risk_columns(analysis: PRAnalysis) -> dict[str, Any]:
    """Return the analysis fields denormalised onto a pull-request read model."""
    return {
        "risk_score": analysis.risk_score,
        "risk_level": analysis.risk_level,
        "analysis_status": analysis.status,
        "findings_count": int(analysis.findings_count or 0),
    }


def _pull_request_read(
    pull_request: PullRequest,
    analysis: PRAnalysis | None,
) -> PullRequestRead:
    """Denormalise the newest analysis onto a pull-request row.

    ``risk_score``, ``risk_level``, ``analysis_status`` and ``findings_count`` live on
    ``pr_analyses``; :class:`~app.schemas.pull_request.PullRequestRead` carries them so a
    list view can render the risk column without a request per row. They stay
    ``None``/``0`` when the pull request has never been analysed.

    Args:
        pull_request: The ``pull_requests`` row.
        analysis: Its newest ``pr_analyses`` row, or ``None``.

    Returns:
        The read model with the risk columns filled in where they exist.
    """
    read = PullRequestRead.model_validate(pull_request)
    if analysis is None:
        return read
    return read.model_copy(update=_risk_columns(analysis))


def _latest_analyses(
    db: Session,
    repository: Repository,
    pull_requests: Sequence[PullRequest],
) -> dict[uuid.UUID, PRAnalysis]:
    """Return ``pull_request_id -> newest analysis`` for one page of pull requests.

    One query for the whole page rather than one per row.
    :meth:`~app.repositories.pr_analysis.PRAnalysisRepo.for_repository` already orders
    newest first, so the first row seen for an id is the newest one.

    Args:
        db: Request-scoped session.
        repository: The repository the page belongs to; its tenancy is already proven.
        pull_requests: The rows on this page.

    Returns:
        A mapping from pull-request id to its newest analysis. Ids with no analysis are
        simply absent.
    """
    ids = [pull_request.id for pull_request in pull_requests]
    if not ids:
        return {}
    analyses = PRAnalysisRepo(db)
    statement = analyses.for_repository(repository.id).where(
        analyses.column("pull_request_id").in_(ids)
    )
    newest: dict[uuid.UUID, PRAnalysis] = {}
    for analysis in db.execute(statement).scalars().all():
        newest.setdefault(analysis.pull_request_id, analysis)
    return newest


def _changed_files(
    db: Session,
    repository: Repository,
    analysis: PRAnalysis | None,
) -> list[ChangedFileRead]:
    """Reconstruct the per-file view of a diff from what the analysis persisted.

    The pipeline's ``DiffAnalysis`` is ephemeral, so this is assembled from the two
    durable records it leaves behind:

    * ``signals["per_file_changes"]`` -- ``path -> count of lines added at head``, which
      is exactly ``additions``. Per-file *deletions* are not persisted (only the diff
      total is), so ``deletions`` stays ``0`` rather than being guessed at.
    * ``impact_graph.nodes`` -- the graph nodes flagged ``is_changed``, grouped by
      ``file_path``, which gives ``changed_symbols``.

    ``change_type`` is reported as ``modified`` for every path: ``per_file_changes`` is
    built from head-side added lines, so it never contains a deleted file, but it does not
    distinguish *added* from *modified* from *renamed*. ``is_test`` is read from the
    ``files`` rows of the latest indexed snapshot -- real data from the indexer, not a
    path guess -- and is ``False`` for a file the index has never seen.

    Args:
        db: Request-scoped session.
        repository: The owning repository.
        analysis: The analysis to read, or ``None``.

    Returns:
        One entry per touched path, ordered by path. Empty when nothing was analysed.
    """
    if analysis is None:
        return []

    per_file = dict(_normalise_signals(analysis.signals).get("per_file_changes") or {})
    symbols: dict[str, list[str]] = {}
    for node in dict(analysis.impact_graph or {}).get("nodes") or []:
        if not isinstance(node, Mapping) or not node.get("is_changed"):
            continue
        path = str(node.get("file_path") or "").strip()
        name = str(node.get("qualified_name") or node.get("label") or "").strip()
        if not path or not name:
            continue
        names = symbols.setdefault(path, [])
        if name not in names:
            names.append(name)

    paths = sorted({*(str(path) for path in per_file if str(path)), *symbols})
    if not paths:
        return []

    version = VersionRepo(db).latest_indexed(
        repository.id,
        organization_id=repository.organization_id,
    )
    test_paths: set[str] = set()
    if version is not None:
        indexed = FileRepo(db).for_paths(version.id, paths)
        test_paths = {file.path for file in indexed if file.is_test}

    return [
        ChangedFileRead(
            path=path,
            change_type=ChangeType.MODIFIED,
            additions=int(per_file.get(path, 0) or 0),
            deletions=0,
            is_test=path in test_paths,
            changed_symbols=symbols.get(path, []),
        )
        for path in paths
    ]


def _gated_findings(
    db: Session,
    analysis: PRAnalysis | None,
    *,
    min_confidence: float,
    severity: Severity | None,
    category: FindingCategory | None,
    finding_status: FindingStatus | None,
    limit: int,
) -> list[Finding]:
    """Apply ADR-0009's dashboard-side gate to one analysis' findings.

    Severity and publication status are filtered in SQL by
    :meth:`~app.repositories.finding.FindingRepo.for_analysis`; confidence and category
    are filtered here because the data-access layer exposes no predicate for either. The
    rows arrive ordered severity-first, so truncation drops the least important.

    Args:
        db: Request-scoped session.
        analysis: The analysis whose findings to read, or ``None``.
        min_confidence: Inclusive confidence floor, ``0..1``.
        severity: Minimum severity, or ``None`` for no severity gate.
        category: Restrict to one category, or ``None`` for all.
        finding_status: Restrict to one publication status, or ``None`` for all.
        limit: Maximum rows returned.

    Returns:
        The matching findings, most severe first.
    """
    if analysis is None:
        return []
    rows = FindingRepo(db).for_analysis(
        analysis.id,
        status=finding_status,
        min_severity=severity,
    )
    floor = min(max(float(min_confidence), 0.0), 1.0)
    matched = [
        finding
        for finding in rows
        if float(finding.confidence or 0.0) >= floor
        and (category is None or finding.category is category)
    ]
    return matched[: max(int(limit), 1)]


def _assert_head_of(pull_request: PullRequest, request: AnalyzeRequest) -> None:
    """Reject an ``AnalyzeRequest`` that names something other than the PR head.

    Args:
        pull_request: The pull request being analysed.
        request: The parsed request body.

    Raises:
        ValidationError: 422 -- ``sha`` is not a prefix of the head commit, or ``ref`` is
            not the head ref.
    """
    head_sha = str(pull_request.head_sha or "").lower()
    requested_sha = str(request.sha or "").strip().lower()
    if requested_sha and not head_sha.startswith(requested_sha):
        raise ValidationError(
            "A pull-request analysis always runs against the pull request's head commit.",
            details={"sha": requested_sha, "head_sha": pull_request.head_sha},
        )
    requested_ref = str(request.ref or "").strip()
    if requested_ref and requested_ref != str(pull_request.head_ref or ""):
        raise ValidationError(
            "A pull-request analysis always runs against the pull request's head ref.",
            details={"ref": requested_ref, "head_ref": pull_request.head_ref},
        )


# ============================================================================ routes ==


@router.get(
    "/repositories/{repository_id}/pull-requests",
    response_model=Page[PullRequestRead],
    summary="List a repository's pull requests",
    responses=_REPO_NOT_FOUND,
)
def list_pull_requests(
    repository: RepoDep,
    pagination: PaginationDep,
    db: SessionDep,
    pr_status: Annotated[
        PullRequestStatus | None,
        Query(alias="status", description="Filter by pull-request state."),
    ] = None,
) -> Page[PullRequestRead]:
    """List the pull requests CodeLens mirrors for one repository, newest first.

    Ordered by GitHub's ``opened_at`` and then by pull-request number, so the order stays
    stable when two pull requests were opened in the same second. Each row carries the
    risk columns denormalised from its newest analysis (``None``/``0`` when it has never
    been analysed), which is what lets the dashboard render the risk column without one
    request per row.

    Requires: any active member of the organization that owns the repository. A repository
    belonging to another organization answers 404, not 403 (ADR-0014).
    """
    pull_requests, total = PullRequestRepo(db).list_for_repository(
        repository.id,
        status=pr_status,
        page=pagination.page,
        page_size=pagination.page_size,
    )
    newest = _latest_analyses(db, repository, pull_requests)
    return Page.create(
        items=[
            _pull_request_read(pull_request, newest.get(pull_request.id))
            for pull_request in pull_requests
        ],
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
    )


#: Upper bound on a single backfill, so one click cannot walk a thousand pull requests.
PR_SYNC_MAX_ITEMS: Final[int] = 100


@router.post(
    "/repositories/{repository_id}/pull-requests/sync",
    response_model=Page[PullRequestRead],
    summary="Backfill open pull requests from GitHub",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such repository in the caller's organization."},
        503: {"description": "The repository has no usable GitHub App installation."},
    },
)
def sync_pull_requests(
    repository: RepoDep,
    db: SessionDep,
    user: CurrentUser,
    pagination: PaginationDep,
) -> Page[PullRequestRead]:
    """Re-read open pull requests from GitHub and store any that are missing.

    Pull requests normally arrive by webhook, which is fine until one does not: a
    delivery fails, the App is installed after a pull request was already open, or the
    deployment was down for a minute. That pull request then never appears at all, with
    nothing in the UI to suggest anything is missing and no way to ask again.

    This is the "ask again". It lists open pull requests through the App installation and
    upserts each one; matching is on GitHub's numeric id, so a pull request already known
    is refreshed rather than duplicated.

    Deliberately does NOT queue analyses. Syncing is about making the list honest, and a
    backfill of ten pull requests should not silently start ten analyses and the LLM
    calls behind them. Analyse the ones worth analysing from the list.

    Requires: any authenticated, active member of the organization.
    """
    installation_id = getattr(repository.installation, "installation_id", None)
    if not installation_id:
        raise ExternalServiceError(
            "This repository has no GitHub App installation, so its pull requests "
            "cannot be re-read.",
            service="github",
            details={"repository_id": str(repository.id)},
        )

    from app.services.github import get_app_auth

    with get_app_auth().installation_client(int(installation_id)) as client:
        raw = client.list_pull_requests(
            repository.owner, repository.name, state="open", max_items=PR_SYNC_MAX_ITEMS
        )

    repo = PullRequestRepo(db)
    created = 0
    for payload in raw:
        _, was_created = repo.upsert_from_webhook(repository, payload)
        created += int(was_created)
    db.commit()

    logger.info(
        "pull_requests_synced",
        repository_id=str(repository.id),
        seen=len(raw),
        created=created,
        user_id=str(user.id),
    )

    rows, total = repo.list_for_repository(
        repository.id,
        status=PullRequestStatus.OPEN,
        page=pagination.page,
        page_size=pagination.page_size,
    )
    return Page[PullRequestRead].create(
        items=[PullRequestRead.model_validate(row) for row in rows],
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
    )


@router.get(
    "/pull-requests/{pull_request_id}",
    response_model=PullRequestDetail,
    summary="Get one pull request with its latest analysis",
    responses=_PR_NOT_FOUND,
)
def get_pull_request(pull_request: PRDep, db: SessionDep) -> PullRequestDetail:
    """Return one pull request with its newest analysis, findings and changed files.

    ``findings`` is the same default set ``GET /pull-requests/{id}/findings`` returns with
    no query parameters: everything at or above ``FINDING_CONFIDENCE_THRESHOLD`` (0.70),
    stage 1 of ADR-0009's publishing gate. Use the dedicated endpoint to widen the gate
    and inspect what was suppressed.

    ``changed_files`` is reconstructed from the analysis' persisted evidence. Per-file
    deletions and the added/renamed/modified distinction are not persisted by the
    pipeline, so ``deletions`` is ``0`` and ``change_type`` is ``modified`` throughout;
    ``path``, ``additions``, ``is_test`` and ``changed_symbols`` are real.

    Requires: any active member of the owning organization. Another organization's pull
    request answers 404, not 403 (ADR-0014).
    """
    analysis = PRAnalysisRepo(db).latest_for_pr(pull_request.id)
    findings = _gated_findings(
        db,
        analysis,
        min_confidence=settings.finding_confidence_threshold,
        severity=None,
        category=None,
        finding_status=None,
        limit=DEFAULT_FINDING_LIMIT,
    )
    detail = PullRequestDetail.from_pull_request(
        pull_request,
        latest_analysis=_analysis_read(db, analysis) if analysis is not None else None,
        findings=[FindingRead.model_validate(finding) for finding in findings],
        changed_files=_changed_files(db, pull_request.repository, analysis),
    )
    if analysis is None:
        return detail
    return detail.model_copy(update=_risk_columns(analysis))


@router.post(
    "/pull-requests/{pull_request_id}/analyze",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue an analysis of a pull request",
    responses={
        **_PR_NOT_FOUND,
        202: {"description": "The job was created, or an identical one already exists."},
        409: {"description": "The repository is disconnected or has analysis disabled."},
        422: {"description": "`sha`/`ref` named something other than the pull-request head."},
    },
)
def analyze_pull_request(
    pull_request: PRDep,
    db: SessionDep,
    user: CurrentUser,
    body: AnalyzeRequest | None = None,
) -> JobRead:
    """Queue a pull-request analysis and return the job to poll.

    Answers **202** with a :class:`~app.schemas.analysis.JobRead`; follow it with
    ``GET /jobs/{job_id}`` or the SSE stream at ``GET /jobs/{job_id}/events``.

    **Idempotent on ``(job_type, repository, head_sha, base_sha)``** (ADR-0007). Asking
    twice for the same commits returns the *existing* job rather than minting a duplicate
    that would post the same comments to the same pull request again. Pass
    ``{"force": true}`` to run it anyway: that mints a distinct job instead of mutating
    the audited original, so the record of what CodeLens said about a commit survives.

    The analysis is always pinned to the pull request's own ``head_sha`` and ``base_sha``.
    ``sha`` and ``ref`` are accepted only when they name that head (a ``sha`` prefix
    counts) and are rejected otherwise rather than silently ignored -- analysing a commit
    that is not on the pull request would produce a review nobody asked for.

    Requires: any active member of the owning organization. A repository that is
    disconnected (``is_active=false``) or has analysis switched off answers 409, matching
    the webhook path, which declines to analyse the same repositories.
    """
    request = body or AnalyzeRequest()
    repository = pull_request.repository
    _assert_head_of(pull_request, request)

    if not repository.is_active or not repository.analysis_enabled:
        raise ConflictError(
            "Analysis is disabled for this repository.",
            details={
                "repository_id": str(repository.id),
                "is_active": bool(repository.is_active),
                "analysis_enabled": bool(repository.analysis_enabled),
            },
        )

    # Imported inside the handler: ``app.workers`` pulls in Celery's task registry, and an
    # API process that never dispatches should not pay for it at import time.
    from app.workers.idempotency import get_or_create_job
    from app.workers.tasks import dispatch_job

    job, created = get_or_create_job(
        db,
        job_type=JobType.PULL_REQUEST_ANALYSIS,
        commit_sha=pull_request.head_sha,
        repository_id=repository.id,
        base_sha=pull_request.base_sha,
        pull_request_id=pull_request.id,
        force=request.force,
    )
    # Commit first. Redis is faster than PostgreSQL, and a task that starts before its own
    # row is durable finds nothing and leaves the job queued forever.
    db.commit()

    # Dispatch a job that was just created, and re-dispatch a non-terminal one that may
    # have lost its dispatch to a broker failure. A finished job is left alone.
    if created or not job.is_terminal:
        dispatch_job(job)
    logger.info(
        "api.pull_request_analysis_requested",
        job_id=str(job.id),
        repository_id=str(repository.id),
        pull_request_id=str(pull_request.id),
        number=pull_request.number,
        head_sha=pull_request.head_sha,
        created=created,
        forced=request.force,
        user_id=str(user.id),
    )
    return JobRead.model_validate(job)


@router.get(
    "/pull-requests/{pull_request_id}/risk",
    response_model=PRAnalysisRead,
    summary="Get a pull request's risk analysis",
    responses={
        404: {
            "description": (
                "No such pull request, it belongs to another organization, or it has "
                "never been analysed."
            )
        }
    },
)
def get_pull_request_risk(pull_request: PRDep, db: SessionDep) -> PRAnalysisRead:
    """Return the newest analysis of a pull request, risk breakdown included.

    ``risk_breakdown`` is the explainable decomposition -- six weighted sub-scores with a
    one-line rationale each -- and ``signals`` is the deterministic evidence bundle the
    risk engine scored (ADR-0008).

    **404 when the pull request has never been analysed.** No zeroed score is invented: a
    total of 0 renders as "this pull request is safe", and an un-analysed pull request is
    exactly the case where that must not be claimed. An analysis that exists but has not
    finished *is* returned, with its ``status`` set and ``risk_score`` null -- "we are
    working on it" is a different answer from "we have nothing".

    Requires: any active member of the owning organization.
    """
    analysis = PRAnalysisRepo(db).latest_for_pr(pull_request.id)
    if analysis is None:
        raise NotFoundError(
            "This pull request has not been analysed yet.",
            details={
                "resource": "PRAnalysis",
                "pull_request_id": str(pull_request.id),
                "head_sha": pull_request.head_sha,
            },
        )
    return _analysis_read(db, analysis)


@router.get(
    "/pull-requests/{pull_request_id}/findings",
    response_model=list[FindingRead],
    summary="List a pull request's findings",
    responses=_PR_NOT_FOUND,
)
def list_pull_request_findings(
    pull_request: PRDep,
    db: SessionDep,
    min_confidence: Annotated[
        float,
        Query(
            ge=0.0,
            le=1.0,
            description=(
                "Inclusive confidence floor. Defaults to FINDING_CONFIDENCE_THRESHOLD, "
                "stage 1 of the ADR-0009 publishing gate. Pass 0 to see everything the "
                "filter dropped."
            ),
        ),
    ] = settings.finding_confidence_threshold,
    severity: Annotated[
        Severity | None,
        Query(description="Minimum severity; 'high' returns high and critical."),
    ] = None,
    category: Annotated[
        FindingCategory | None,
        Query(description="Restrict to one finding category."),
    ] = None,
    finding_status: Annotated[
        FindingStatus | None,
        Query(
            alias="status",
            description="Publication status. Omit for every status, suppressed included.",
        ),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=MAX_FINDING_LIMIT, description="Maximum findings returned."),
    ] = DEFAULT_FINDING_LIMIT,
) -> list[FindingRead]:
    """List the findings of the pull request's newest analysis, most severe first.

    **The defaults mirror what GitHub sees.** ``min_confidence`` defaults to
    ``FINDING_CONFIDENCE_THRESHOLD`` (**0.70**), the confidence gate every finding must
    clear before it can become a review comment (ADR-0009, stage 1), so the dashboard's
    default view is the set the pull-request comment would carry.

    Two of the filter's other gates are deliberately *not* applied by default. ``status``
    is unset, so suppressed findings are included -- ADR-0009 keeps every dropped finding
    on disk with its reason precisely so precision can be measured rather than guessed,
    and that reason is appended to the finding's ``evidence``. ``severity`` is unset for
    the same reason: stage 5 of the filter sends anything below ``MIN_SEVERITY_TO_PUBLISH``
    (``medium``) to *the dashboard only*, and this endpoint is the dashboard. Set either
    parameter to narrow the view.

    Only the newest analysis is read. Findings from a superseded head commit describe code
    that is no longer in the pull request, and showing them would report problems that
    have already been pushed away.

    Requires: any active member of the owning organization.
    """
    analysis = PRAnalysisRepo(db).latest_for_pr(pull_request.id)
    findings = _gated_findings(
        db,
        analysis,
        min_confidence=min_confidence,
        severity=severity,
        category=category,
        finding_status=finding_status,
        limit=limit,
    )
    return [FindingRead.model_validate(finding) for finding in findings]
