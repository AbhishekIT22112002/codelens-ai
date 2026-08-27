"""Repository connection, configuration and the dashboard scorecards.

Seven endpoints (build-contract section 5): the CRUD surface a user drives from the
"Repositories" page, plus the two read-only scorecards -- ``/health`` and ``/hotspots`` --
the dashboard renders from the latest **indexed** snapshot.

Three behaviours are worth knowing before reading the code:

**Connecting without GitHub credentials works.**  ``POST /repositories`` prefers the
GitHub App: given a ``full_name`` and an installation it fetches the real repository
object so ``github_repo_id``, ``default_branch``, ``is_private`` and ``clone_url`` are
GitHub's own.  When the App is not configured -- a supported mode, build-contract
section 15 -- it falls back to a synthesised payload built from the name or the clone URL
and connects the repository anyway.  Because that path cannot learn GitHub's numeric id,
it mints a **stable negative** one from the name (:func:`_synthetic_github_id`), which
keeps ``UniqueConstraint(organization_id, github_repo_id)`` meaningful instead of
collapsing every credential-less repository onto ``0``.

**The scorecards degrade rather than 404.**  A repository that has never finished an
index has no snapshot to measure, so ``/health`` returns a zeroed
:class:`~app.schemas.repository.RepositoryHealth` and ``/hotspots`` an empty list.  That
is the honest answer -- "nothing measured yet" -- and it keeps the dashboard renderable
the moment a repository is connected.

**Tenancy is settled by the dependency, not here.**  Every path with an id resolves
through :data:`~app.api.deps.RepoDep`, which reports another organization's repository as
404 rather than 403 (ADR-0014).  No route in this module looks a repository up itself.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Final
from urllib.parse import urlsplit

from fastapi import APIRouter, Query, status

from app.api.deps import AdminUser, CurrentUser, OrgDep, PaginationDep, RepoDep, SessionDep
from app.core.errors import (
    CodeLensError,
    ConflictError,
    ExternalServiceError,
    NotFoundError,
)
from app.core.logging import get_logger
from app.models.enums import FindingStatus
from app.repositories import (
    FileRepo,
    FindingRepo,
    InstallationRepo,
    MetricsRepo,
    PRAnalysisRepo,
    PullRequestRepo,
    RepositoryRepo,
    RiskProfileRepo,
    VersionRepo,
)
from app.schemas.analysis import PRAnalysisRead
from app.schemas.common import Page
from app.schemas.repository import (
    HealthPoint,
    HighRiskModule,
    HotspotRead,
    RepositoryCreate,
    RepositoryDetail,
    RepositoryHealth,
    RepositoryRead,
    RepositoryStats,
    RepositoryUpdate,
)
from app.schemas.version import RepositoryVersionRead
from app.services.ai.vector_store import get_vector_store
from app.services.risk.weights import level_for_score

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.github_installation import GitHubInstallation
    from app.models.organization import Organization
    from app.models.pr_analysis import PRAnalysis
    from app.models.repository import Repository
    from app.repositories.metrics import HotspotRow

__all__ = [
    "COMPLEXITY_SATURATION",
    "CRITICAL_SECURITY_PENALTY",
    "DEFAULT_HOTSPOT_LIMIT",
    "HEALTHY_TEST_FILE_RATIO",
    "HEALTH_TREND_ANALYSES",
    "HEALTH_WEIGHTS",
    "HIGH_RISK_MODULE_COUNT",
    "HOTSPOT_ALERT_SCORE",
    "MAX_HOTSPOT_LIMIT",
    "SECURITY_PENALTY",
    "router",
]

logger = get_logger(__name__)

router = APIRouter()

#: Hotspots returned by ``GET /repositories/{id}/hotspots`` when ``?limit`` is omitted.
DEFAULT_HOTSPOT_LIMIT: Final[int] = 20

#: Hard ceiling on ``?limit`` -- the dashboard renders a ranked table, not a file listing.
MAX_HOTSPOT_LIMIT: Final[int] = 200

#: Hotspot score at or above which a file is counted in ``RepositoryHealth.hotspot_count``.
#: ``hotspot_score`` is a *relative* 0..100 ranking within one repository
#: (``codelens_analyzer.metrics.hotspots``), so this is "in the worst tier of this
#: repository", not an absolute defect claim.
HOTSPOT_ALERT_SCORE: Final[float] = 60.0

#: Hotspots surfaced as ``RepositoryHealth.high_risk_modules``.
HIGH_RISK_MODULE_COUNT: Final[int] = 5

#: Completed pull-request analyses folded into the health score and its trend series.
HEALTH_TREND_ANALYSES: Final[int] = 60

#: Share of files that are tests at which ``test_score`` reaches 100. A quarter of the
#: files being tests is a healthy ratio for the languages CodeLens parses; more than that
#: earns no extra credit.
HEALTHY_TEST_FILE_RATIO: Final[float] = 0.25

#: Average cyclomatic complexity that maps to a maximal ``complexity_score``.
COMPLEXITY_SATURATION: Final[float] = 15.0

#: Points deducted from ``security_score`` per security finding per recent analysis.
SECURITY_PENALTY: Final[float] = 5.0

#: Points deducted per *critical* security finding per recent analysis.
CRITICAL_SECURITY_PENALTY: Final[float] = 20.0

#: How ``health_score`` mixes its four components. Sums to 1.0.
HEALTH_WEIGHTS: Final[dict[str, float]] = {
    "risk": 0.35,
    "complexity": 0.30,
    "tests": 0.20,
    "security": 0.15,
}

#: Clone URL schemes we accept, mirroring ``RepositoryCreate``'s validator.
_SCP_LIKE_PREFIX: Final[str] = "git@"


# ======================================================================================
# Collection
# ======================================================================================


@router.get(
    "/repositories",
    response_model=Page[RepositoryRead],
    summary="List connected repositories",
    responses={401: {"description": "Missing, expired or invalid bearer token."}},
)
def list_repositories(
    db: SessionDep,
    organization: OrgDep,
    pagination: PaginationDep,
    q: Annotated[
        str | None,
        Query(max_length=255, description="Case-insensitive substring of the name or full name."),
    ] = None,
    analysis_enabled: Annotated[
        bool | None,
        Query(description="Filter on the automatic-analysis switch. Omit for both."),
    ] = None,
    installation_id: Annotated[
        uuid.UUID | None,
        Query(description="Restrict to one GitHub App installation (the CodeLens UUID)."),
    ] = None,
    include_inactive: Annotated[
        bool,
        Query(description="Include repositories that have been disconnected."),
    ] = False,
) -> Page[RepositoryRead]:
    """List the caller's organization's repositories, alphabetically by full name.

    Ordered by ``full_name`` so the page is stable between requests. Disconnected
    repositories (``is_active = false``, set when the GitHub App loses access) are hidden
    unless ``include_inactive`` is set.

    Requires: any authenticated, active member of the organization. Repositories
    belonging to other organizations are not merely filtered out -- the query never
    selects them.
    """
    rows, total = RepositoryRepo(db).list_for_org(
        organization.id,
        q=q,
        page=pagination.page,
        page_size=pagination.page_size,
        is_active=None if include_inactive else True,
        analysis_enabled=analysis_enabled,
        installation_id=installation_id,
    )
    # One grouped aggregate for the whole page, rather than letting the client ask per
    # row. See RepositoryRead.open_pr_count for why that matters.
    open_counts = PullRequestRepo(db).open_counts_for([row.id for row in rows])

    items: list[RepositoryRead] = []
    for row in rows:
        item = RepositoryRead.model_validate(row)
        item.open_pr_count = open_counts.get(row.id, 0)
        items.append(item)

    return Page[RepositoryRead].create(
        items=items,
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
    )


@router.post(
    "/repositories",
    response_model=RepositoryRead,
    status_code=status.HTTP_201_CREATED,
    summary="Connect a repository",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "The named installation does not exist for this organization."},
        409: {"description": "The repository is already connected to this organization."},
        422: {"description": "Neither or both of full_name and clone_url were supplied."},
    },
)
def connect_repository(
    body: RepositoryCreate,
    db: SessionDep,
    organization: OrgDep,
    user: CurrentUser,
) -> RepositoryRead:
    """Connect a repository to CodeLens by ``full_name`` or by ``clone_url``.

    Exactly one of the two is required (enforced by
    :class:`~app.schemas.repository.RepositoryCreate`):

    * ``full_name`` -- ``"owner/name"``. When a GitHub App installation covers it, the
      real repository object is fetched so ids, branch, visibility and URLs are GitHub's
      own. When the App is not configured the repository is still connected from a
      derived public clone URL (build-contract section 15) under a stable synthetic id.
    * ``clone_url`` -- any URL git can clone. No GitHub credentials are involved.

    Re-connecting a repository that was previously **disconnected** reactivates it in
    place, preserving its indexed history. Re-connecting one that is already connected is
    a **409**, not a silent no-op -- and the conflict names the existing id.

    Connecting does not index anything: follow with
    ``POST /repositories/{repository_id}/analyze``.

    Requires: any authenticated, active member of the organization.
    """
    repositories = RepositoryRepo(db)

    if body.full_name:
        owner, _, name = body.full_name.partition("/")
        installation = _select_installation(db, organization, body, owner)
        payload = _github_payload(owner, name, installation, body)
    else:
        owner, name = _split_clone_url(str(body.clone_url))
        installation = None
        payload = _clone_url_payload(owner, name, str(body.clone_url), body)

    full_name = str(payload["full_name"])
    existing = repositories.get_by_full_name(organization.id, full_name)
    if existing is not None and existing.is_active:
        raise ConflictError(
            f"{full_name} is already connected to this organization.",
            code="repository_already_connected",
            details={"repository_id": str(existing.id), "full_name": full_name},
        )

    repository, created = repositories.upsert_from_github(organization.id, installation, payload)
    updates: dict[str, Any] = {"analysis_enabled": body.analysis_enabled}
    if not repository.is_active:
        updates["is_active"] = True
    if body.default_branch:
        updates["default_branch"] = body.default_branch
    repositories.update(repository, **updates)
    db.commit()

    logger.info(
        "repository_connect",
        repository_id=str(repository.id),
        organization_id=str(organization.id),
        user_id=str(user.id),
        full_name=repository.full_name,
        created=created,
        reactivated=existing is not None,
        installation_id=str(installation.id) if installation is not None else None,
    )
    return RepositoryRead.model_validate(repository)


# ======================================================================================
# Single repository
# ======================================================================================


@router.get(
    "/repositories/{repository_id}",
    response_model=RepositoryDetail,
    summary="Get a repository with its dashboard summary",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such repository in the caller's organization."},
    },
)
def get_repository(repository: RepoDep, db: SessionDep) -> RepositoryDetail:
    """Return one repository plus the numbers its dashboard header shows.

    The summary is built from the **latest indexed** snapshot only: file, symbol and
    relationship counts, the language breakdown, the count of open pull requests and the
    most recent pull-request analysis. A half-finished or failed index contributes
    nothing, so the counts never briefly show a partial snapshot.

    A repository that has never been indexed returns zeroed ``stats`` and a null
    ``latest_version`` rather than an error.

    Requires: any authenticated, active member of the owning organization.
    """
    latest_version = VersionRepo(db).latest_indexed(repository.id)
    stats = RepositoryRepo(db).stats(repository.id)
    last_analysis = _latest_analysis(db, repository)

    return RepositoryDetail(
        # open_pr_count is excluded from the dump and passed explicitly below.
        # RepositoryRead now declares it (so the LIST can serve it too) but validating
        # from the ORM row leaves it at its default of 0 -- there is no such column.
        # Without the exclusion this is a duplicate keyword and the endpoint 500s.
        **RepositoryRead.model_validate(repository).model_dump(exclude={"open_pr_count"}),
        latest_version=(
            RepositoryVersionRead.model_validate(latest_version)
            if latest_version is not None
            else None
        ),
        stats=RepositoryStats.model_validate(stats),
        open_pr_count=PullRequestRepo(db).open_count(repository.id),
        last_analysis=last_analysis,
    )


@router.patch(
    "/repositories/{repository_id}",
    response_model=RepositoryRead,
    summary="Update a repository's analysis configuration",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        403: {"description": "The caller is not an admin or owner."},
        404: {"description": "No such repository, or no such risk profile."},
    },
)
def update_repository(
    repository: RepoDep,
    body: RepositoryUpdate,
    db: SessionDep,
    actor: AdminUser,
) -> RepositoryRead:
    """Change ``analysis_enabled``, ``risk_profile_id`` or ``settings``.

    True PATCH semantics: a key omitted from the body is left untouched, and an explicit
    ``null`` clears the column. ``settings`` is **replaced**, not merged -- send the whole
    blob you want stored, which is what makes "remove this key" expressible at all.
    Passing ``settings: null`` resets it to ``{}``.

    ``risk_profile_id`` is validated against the profiles this tenant may use (its own,
    plus the shared global ones); an id naming another organization's profile is a 404,
    for the same reason a foreign repository id is.

    Requires: **admin** or **owner** -- this switch decides whether CodeLens spends
    analysis budget on the repository at all.
    """
    changes = body.model_dump(exclude_unset=True)
    repositories = RepositoryRepo(db)

    if "risk_profile_id" in changes and changes["risk_profile_id"] is not None:
        profile_id = changes["risk_profile_id"]
        profile = RiskProfileRepo(db).get_for_org(profile_id, repository.organization_id)
        if profile is None:
            raise NotFoundError(
                "Risk profile not found",
                details={"resource": "RiskProfile", "id": str(profile_id)},
            )

    if "settings" in changes:
        repositories.apply_settings(repository, changes.pop("settings") or {}, replace=True)
    if changes:
        repositories.update(repository, **changes)
    db.commit()

    logger.info(
        "repository_updated",
        repository_id=str(repository.id),
        user_id=str(actor.id),
        fields=sorted(body.model_dump(exclude_unset=True)),
    )
    return RepositoryRead.model_validate(repository)


@router.delete(
    "/repositories/{repository_id}",
    # Explicitly ``None``: FastAPI would otherwise infer a response model from the ``->
    # None`` return annotation, and a 204 must not declare a body.
    response_model=None,
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disconnect and delete a repository",
    responses={
        204: {"description": "Deleted."},
        401: {"description": "Missing, expired or invalid bearer token."},
        403: {"description": "The caller is not an admin or owner."},
        404: {"description": "No such repository in the caller's organization."},
    },
)
def delete_repository(repository: RepoDep, db: SessionDep, actor: AdminUser) -> None:
    """Delete a repository and everything derived from it.

    Irreversible. PostgreSQL cascades the delete to its versions, files, symbols,
    relationships, metrics, pull requests, analyses, findings, jobs, impact analyses and
    assistant conversations (every relationship is declared ``passive_deletes``, so the
    work happens in one statement rather than as thousands of ORM deletes).

    To stop analysing a repository **without** losing its history, PATCH
    ``analysis_enabled: false`` instead.

    Requires: **admin** or **owner**.
    """
    logger.warning(
        "repository_deleted",
        repository_id=str(repository.id),
        organization_id=str(repository.organization_id),
        user_id=str(actor.id),
        full_name=repository.full_name,
    )

    # Drop the embeddings BEFORE the row, because the row is the only record of what to
    # drop. PostgreSQL cascades reach nothing in Qdrant, so deleting first would strand
    # every point this repository ever produced with nothing left pointing at them --
    # invisible in the UI, and permanent.
    #
    # The points carry no source text (see ``settings.store_chunk_text``), but they do
    # carry file paths and symbol names, and this endpoint is what someone uses to say
    # "remove my code from your service". Leaving anything behind makes that a lie.
    #
    # Ordering it this way also makes failure safe: the repository is still here, so the
    # caller can simply delete again and the purge is retried. ``available`` separates a
    # deployment with no vector store -- nothing was ever written, nothing to remove --
    # from a store that is present and refused.
    store = get_vector_store()
    if store.available and not store.delete_repository(repository.id):
        raise ExternalServiceError(
            "Could not remove this repository's search index; nothing was deleted. "
            "Please try again.",
            code="vector_purge_failed",
            details={"repository_id": str(repository.id)},
        )

    RepositoryRepo(db).delete(repository)
    db.commit()


# ======================================================================================
# Scorecards
# ======================================================================================


@router.get(
    "/repositories/{repository_id}/health",
    response_model=RepositoryHealth,
    summary="Get the repository health scorecard",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such repository in the caller's organization."},
    },
)
def get_repository_health(repository: RepoDep, db: SessionDep) -> RepositoryHealth:
    """Score a repository's health from its latest indexed snapshot and recent analyses.

    Four components, every one derived from stored evidence rather than a model:

    * ``complexity_score`` (higher is worse) -- the share of symbols at or above the
      high-complexity threshold, blended with average cyclomatic complexity.
    * ``test_score`` (higher is better) -- the share of indexed files that are tests,
      saturating at :data:`HEALTHY_TEST_FILE_RATIO`.
    * ``security_score`` (higher is better) -- 100 minus a penalty per security finding
      per recent analysis, weighted towards critical ones.
    * ``risk_score`` (higher is worse) -- the mean risk score of recent **completed**
      pull-request analyses.

    ``health_score`` mixes them by :data:`HEALTH_WEIGHTS`. ``trend`` is one point per
    calendar day on which an analysis completed.

    Evidence, not prophecy: a repository with no analysed pull requests has no security
    or risk evidence, so those components score 100 and 0 respectively -- read that as
    "nothing has gone wrong yet", not as a clean bill of health. A repository that has
    never been indexed returns the fully zeroed scorecard.

    Requires: any authenticated, active member of the owning organization.
    """
    version = VersionRepo(db).latest_indexed(repository.id)
    if version is None:
        logger.info("repository_health_no_index", repository_id=str(repository.id))
        return RepositoryHealth(repository_id=repository.id)

    stats = RepositoryRepo(db).stats(repository.id)
    aggregate = MetricsRepo(db).aggregate(version.id)
    hotspots = MetricsRepo(db).hotspots(version.id, limit=MAX_HOTSPOT_LIMIT)
    analyses = PRAnalysisRepo(db).history(repository.id, limit=HEALTH_TREND_ANALYSES)
    test_files = len(FileRepo(db).test_files(version.id))

    file_count = int(stats["files"])
    complexity_score = _complexity_score(aggregate)
    test_score = _test_score(test_files, file_count)
    security_score = _security_score(analyses)
    risk_score = _mean((_risk_of(analysis) for analysis in analyses), default=0.0)

    # Only score what was actually measured.
    #
    # risk and security are both derived from recent PR analyses. With none -- a
    # repository that has been indexed but never had a pull request reviewed -- risk
    # defaults to 0 and security to 100, and the old formula read those as a perfect
    # result: 0.35*(100-0) + 0.15*100 = 50 points awarded for the absence of evidence.
    # A freshly connected repository scored 78 before anything had been checked, which
    # is worse than no number at all because it looks like a verdict.
    #
    # So the weights are re-normalised over the components that have evidence behind
    # them. Complexity and tests always do -- they come from the index itself. Risk and
    # security only count once at least one analysis exists. `unmeasured` names what was
    # left out so the UI can say so rather than implying a clean bill of health.
    measured: dict[str, float] = {
        "complexity": 100.0 - complexity_score,
        "tests": test_score,
    }
    unmeasured: list[str] = []
    if analyses:
        measured["risk"] = 100.0 - risk_score
        measured["security"] = security_score
    else:
        unmeasured = ["risk", "security"]

    total_weight = sum(HEALTH_WEIGHTS[name] for name in measured)
    health_score = _clamp(
        sum(HEALTH_WEIGHTS[name] * value for name, value in measured.items()) / total_weight
    )

    return RepositoryHealth(
        repository_id=repository.id,
        health_score=round(health_score, 2),
        unmeasured=unmeasured,
        risk_score=round(risk_score, 2),
        complexity_score=round(complexity_score, 2),
        security_score=round(security_score, 2),
        test_score=round(test_score, 2),
        hotspot_count=sum(1 for row in hotspots if row.hotspot_score >= HOTSPOT_ALERT_SCORE),
        files=file_count,
        symbols=int(stats["symbols"]),
        dependencies=int(stats["relationships"]),
        high_risk_modules=[_high_risk_module(row) for row in hotspots[:HIGH_RISK_MODULE_COUNT]],
        trend=_health_trend(analyses),
    )


@router.get(
    "/repositories/{repository_id}/hotspots",
    response_model=list[HotspotRead],
    summary="List the repository's complexity/churn hotspots",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such repository in the caller's organization."},
    },
)
def list_hotspots(
    repository: RepoDep,
    db: SessionDep,
    limit: Annotated[
        int,
        Query(ge=1, le=MAX_HOTSPOT_LIMIT, description="Maximum hotspots to return."),
    ] = DEFAULT_HOTSPOT_LIMIT,
    min_score: Annotated[
        float,
        Query(ge=0.0, le=100.0, description="Ignore files scoring below this."),
    ] = 0.0,
) -> list[HotspotRead]:
    """Rank the latest indexed snapshot's files by hotspot score, worst first.

    A hotspot combines complexity, git churn, graph centrality and defect history into a
    ``0..100`` score (``codelens_analyzer.metrics.hotspots``). The score is **relative to
    this repository**: the worst file approaches 100 and an untouched, simple, unreferenced
    file scores 0, so a score is a ranking signal, not a cross-repository measurement.
    ``risk_level`` buckets it with the same thresholds the risk engine uses.

    Returns an empty list -- not a 404 -- when the repository has never been indexed.

    Requires: any authenticated, active member of the owning organization.
    """
    version = VersionRepo(db).latest_indexed(repository.id)
    if version is None:
        return []
    rows = MetricsRepo(db).hotspots(version.id, limit=limit, min_score=min_score)
    return [_hotspot_read(row) for row in rows]


# ======================================================================================
# Connect helpers
# ======================================================================================


def _select_installation(
    db: Session,
    organization: Organization,
    body: RepositoryCreate,
    owner: str,
) -> GitHubInstallation | None:
    """Choose the GitHub App installation that should cover ``owner``.

    An explicit ``installation_id`` wins and must belong to the caller's tenant.
    Otherwise the organization's installations are searched for one whose account login
    matches the repository owner, falling back to the first one it has.

    Args:
        db: Request-scoped session.
        organization: The caller's tenant.
        body: The connect request.
        owner: Repository owner login from ``full_name``.

    Returns:
        The installation, or ``None`` when the organization has none.

    Raises:
        NotFoundError: An explicit ``installation_id`` names no installation of this
            tenant (404, not 403 -- ADR-0014).
    """
    installations = InstallationRepo(db)
    if body.installation_id is not None:
        chosen = installations.get_for_org(body.installation_id, organization.id)
        if chosen is None:
            raise NotFoundError(
                "Installation not found",
                details={"resource": "GitHubInstallation", "id": str(body.installation_id)},
            )
        return chosen

    candidates = installations.list_for_organization(organization.id)
    target = owner.casefold()
    for candidate in candidates:
        if str(candidate.account_login or "").casefold() == target:
            return candidate
    return candidates[0] if candidates else None


def _github_payload(
    owner: str,
    name: str,
    installation: GitHubInstallation | None,
    body: RepositoryCreate,
) -> dict[str, Any]:
    """Build the repository payload for a ``full_name`` connection.

    Fetches the real GitHub object when an installation and App credentials are both
    available; otherwise synthesises one from the name so the repository can still be
    connected and cloned publicly (build-contract section 15).

    Args:
        owner: Repository owner login.
        name: Repository name.
        installation: The installation to authenticate as, if any.
        body: The connect request (supplies an optional ``default_branch``).

    Returns:
        A GitHub-shaped repository object for
        :meth:`~app.repositories.repository.RepositoryRepo.upsert_from_github`.

    Raises:
        NotFoundError: GitHub answered 404 -- the repository does not exist, or the
            installation does not cover it.
    """
    fetched = _fetch_github_repository(installation, owner, name)
    if fetched is not None:
        return fetched

    full_name = f"{owner}/{name}"
    return {
        "id": _synthetic_github_id(full_name),
        "full_name": full_name,
        "name": name,
        "owner": {"login": owner},
        "default_branch": body.default_branch or "main",
        "private": False,
        "clone_url": f"https://github.com/{full_name}.git",
        "html_url": f"https://github.com/{full_name}",
        "language": None,
    }


def _fetch_github_repository(
    installation: GitHubInstallation | None,
    owner: str,
    name: str,
) -> dict[str, Any] | None:
    """Fetch a repository from the GitHub API, or ``None`` when that is not possible.

    Returning ``None`` is the graceful-degradation path: no installation, no App
    credentials, or an upstream failure that is not the caller's fault all mean "connect
    it from a public clone URL instead" rather than a 502 (build-contract section 15).
    A 404 is different -- it is about *this* request, so it is raised.

    Args:
        installation: The installation to authenticate as, if any.
        owner: Repository owner login.
        name: Repository name.

    Returns:
        GitHub's repository object, or ``None``.

    Raises:
        NotFoundError: GitHub answered 404 for this repository.
    """
    if installation is None:
        return None

    from app.services.github import get_app_auth

    auth = get_app_auth()
    if not auth.is_configured():
        logger.warning("repository_connect_github_not_configured", full_name=f"{owner}/{name}")
        return None

    try:
        with auth.installation_client(int(installation.installation_id)) as client:
            return client.get_repo(owner, name)
    except CodeLensError as exc:
        if int(exc.details.get("status") or 0) == 404:
            raise NotFoundError(
                f"GitHub has no repository {owner}/{name}, or this installation cannot see it.",
                details={"resource": "GitHubRepository", "id": f"{owner}/{name}"},
            ) from exc
        logger.warning(
            "repository_connect_github_unavailable",
            full_name=f"{owner}/{name}",
            code=exc.code,
            error=exc.message,
        )
        return None
    except Exception as exc:  # noqa: BLE001 - connecting must not depend on GitHub being up
        logger.warning(
            "repository_connect_github_error",
            full_name=f"{owner}/{name}",
            error=str(exc),
        )
        return None


def _clone_url_payload(
    owner: str,
    name: str,
    clone_url: str,
    body: RepositoryCreate,
) -> dict[str, Any]:
    """Build the repository payload for a ``clone_url`` connection.

    No network call: everything is derived from the URL. The numeric id is synthetic and
    negative, keyed on the URL rather than the name, so two hosts serving ``owner/name``
    do not collide.

    Args:
        owner: Owner segment parsed from the URL.
        name: Repository name parsed from the URL.
        clone_url: The URL as supplied.
        body: The connect request (supplies an optional ``default_branch``).

    Returns:
        A GitHub-shaped repository object.
    """
    full_name = f"{owner}/{name}"
    return {
        "id": _synthetic_github_id(clone_url),
        "full_name": full_name,
        "name": name,
        "owner": {"login": owner},
        "default_branch": body.default_branch or "main",
        "private": False,
        "clone_url": clone_url,
        "html_url": _html_url_for(clone_url),
        "language": None,
    }


def _split_clone_url(clone_url: str) -> tuple[str, str]:
    """Split a clone URL into ``(owner, name)``.

    Handles ``https://host/owner/name.git``, ``ssh://git@host/owner/name``, the SCP-like
    ``git@host:owner/name.git`` and deeper paths such as GitLab subgroups, where the last
    two segments are taken. A single-segment path uses the host as the owner so the
    ``owner/name`` shape -- which the whole schema assumes -- always holds.

    Args:
        clone_url: Any URL git can clone.

    Returns:
        ``(owner, name)``, with ``.git`` stripped from the name.
    """
    text = clone_url.strip()
    if text.startswith(_SCP_LIKE_PREFIX) and "://" not in text:
        host, _, path = text.partition(":")
        host = host.split("@", 1)[-1]
    else:
        parts = urlsplit(text)
        host = parts.hostname or "git"
        path = parts.path

    segments = [segment for segment in path.strip("/").split("/") if segment]
    if not segments:
        return host, "repository"
    name = segments[-1].removesuffix(".git") or "repository"
    owner = segments[-2] if len(segments) >= 2 else host
    return owner, name


def _html_url_for(clone_url: str) -> str:
    """Derive a browsable URL from a clone URL (best effort, never raises)."""
    text = clone_url.strip()
    if text.startswith(_SCP_LIKE_PREFIX) and "://" not in text:
        host, _, path = text.partition(":")
        return f"https://{host.split('@', 1)[-1]}/{path.strip('/').removesuffix('.git')}"
    parts = urlsplit(text)
    host = parts.hostname or ""
    return f"https://{host}/{parts.path.strip('/').removesuffix('.git')}" if host else text


def _synthetic_github_id(seed: str) -> int:
    """Derive a stable, negative stand-in for ``repositories.github_repo_id``.

    ``UniqueConstraint(organization_id, github_repo_id)`` is what stops one repository
    being connected twice. A credential-less connection cannot learn GitHub's id, and
    defaulting every such row to ``0`` would let the *second* public repository connected
    to a tenant collide with the first. Hashing the name (or URL) instead gives a
    deterministic id -- reconnecting the same repository lands on the same row -- and
    making it **negative** guarantees it can never be mistaken for, or collide with, a
    real GitHub id, which is always positive.

    Args:
        seed: ``"owner/name"`` for a name-based connection, the URL for a URL-based one.

    Returns:
        A negative integer that fits comfortably in ``BIGINT``.
    """
    digest = hashlib.sha256(seed.strip().casefold().encode("utf-8")).digest()
    return -(int.from_bytes(digest[:6], "big") | 1)


# ======================================================================================
# Scorecard helpers
# ======================================================================================


def _latest_analysis(db: Session, repository: Repository) -> PRAnalysisRead | None:
    """Return the repository's most recent pull-request analysis, or ``None``."""
    statement = PRAnalysisRepo(db).for_repository(repository.id).limit(1)
    analysis = db.execute(statement).scalars().first()
    if analysis is None:
        return None
    summary = FindingRepo(db).counts_by_severity_for_status(analysis.id, FindingStatus.PUBLISHED)
    return PRAnalysisRead.model_validate(analysis).model_copy(update={"findings_summary": summary})


def _hotspot_read(row: HotspotRow) -> HotspotRead:
    """Validate one ranked hotspot row and band its score into a risk level."""
    return HotspotRead.model_validate(row).model_copy(
        update={"risk_level": level_for_score(row.hotspot_score)}
    )


def _high_risk_module(row: HotspotRow) -> HighRiskModule:
    """Summarise a hotspot as a health-page entry with a human-readable rationale."""
    reasons: list[str] = []
    if row.complexity:
        reasons.append(f"complexity {row.complexity}")
    if row.churn_30d:
        reasons.append(f"{row.churn_30d} commits in 30d")
    if row.fan_in:
        reasons.append(f"{row.fan_in} dependants")
    if row.author_count > 1:
        reasons.append(f"{row.author_count} authors")
    return HighRiskModule(
        path=row.path,
        risk_score=round(float(row.hotspot_score), 2),
        complexity=int(row.complexity),
        fan_in=int(row.fan_in),
        churn_30d=int(row.churn_30d),
        reason=", ".join(reasons) or None,
    )


def _complexity_score(aggregate: dict[str, Any]) -> float:
    """Fold a snapshot's complexity aggregate into a ``0..100`` score (higher is worse)."""
    symbols = max(int(aggregate.get("symbol_count") or 0), 1)
    high_ratio = float(aggregate.get("high_complexity_count") or 0) / symbols
    average = float(aggregate.get("avg_complexity") or 0.0)
    saturated = min(average / COMPLEXITY_SATURATION, 1.0)
    return _clamp(100.0 * (0.6 * high_ratio + 0.4 * saturated))


def _test_score(test_files: int, total_files: int) -> float:
    """Score test coverage by file share (higher is better)."""
    if total_files <= 0:
        return 0.0
    ratio = test_files / total_files
    return _clamp(100.0 * min(ratio / HEALTHY_TEST_FILE_RATIO, 1.0))


def _security_score(analyses: list[PRAnalysis]) -> float:
    """Score security from the findings recent analyses actually produced.

    With no analyses there is no evidence either way; the score is 100 because nothing has
    gone wrong, not because anything has been proven safe.
    """
    if not analyses:
        return 100.0
    total = _mean((_signal(analysis, "security_findings") for analysis in analyses), default=0.0)
    critical = _mean(
        (_signal(analysis, "critical_security_findings") for analysis in analyses),
        default=0.0,
    )
    penalty = critical * CRITICAL_SECURITY_PENALTY + max(total - critical, 0.0) * SECURITY_PENALTY
    return _clamp(100.0 - penalty)


def _health_trend(analyses: list[PRAnalysis]) -> list[HealthPoint]:
    """Collapse completed analyses into one point per calendar day, oldest first."""
    buckets: dict[datetime, list[PRAnalysis]] = {}
    for analysis in analyses:
        stamp = analysis.completed_at or analysis.created_at
        if stamp is None:
            continue
        moment = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
        day = moment.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        buckets.setdefault(day, []).append(analysis)

    points: list[HealthPoint] = []
    for day in sorted(buckets):
        rows = buckets[day]
        risk = _mean((_risk_of(row) for row in rows), default=0.0)
        points.append(
            HealthPoint(
                date=day,
                health_score=round(_clamp(100.0 - risk), 2),
                risk_score=round(risk, 2),
                pr_count=len({row.pull_request_id for row in rows}),
            )
        )
    return points


def _risk_of(analysis: PRAnalysis) -> float:
    """Return an analysis' risk score as a float, treating a missing score as ``0``."""
    return float(analysis.risk_score or 0.0)


def _signal(analysis: PRAnalysis, key: str) -> float:
    """Read one numeric key out of a persisted ``pr_analyses.signals`` blob."""
    signals = analysis.signals if isinstance(analysis.signals, dict) else {}
    try:
        return float(signals.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _mean(values: Any, *, default: float) -> float:
    """Arithmetic mean of an iterable of floats, or ``default`` when it is empty."""
    collected = [float(value) for value in values]
    return sum(collected) / len(collected) if collected else default


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    """Clamp a score into ``low..high`` (the range every health field declares)."""
    return max(low, min(high, value))
