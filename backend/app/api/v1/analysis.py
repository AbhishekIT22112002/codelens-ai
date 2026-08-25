"""Starting a repository index, and reading the snapshot it produced.

Two endpoints (build-contract section 5). ``POST /repositories/{id}/analyze`` is the only
way a human starts an index; ``GET /repositories/{id}/analysis`` reads the latest one that
finished.

**Nothing expensive happens in the request.** The route resolves a commit, creates (or
finds) a job row, commits, and *then* enqueues the Celery task -- in that order. Redis is
faster than a PostgreSQL commit, so dispatching first lets a worker start, fail to find
its own row, and leave a job queued forever (``app.workers.idempotency``). The route never
calls :func:`app.services.analysis.orchestrator.run_repository_index` itself.

**Idempotency (ADR-0007).** ``analysis_jobs.idempotency_key`` is
``sha256(job_type, repository_id, commit_sha, base_sha)`` with a unique constraint behind
it, so asking twice for the same analysis of the same commit *cannot* produce two rows --
not even from two API processes racing on the same click. This module does not rebuild
that key; :func:`app.workers.idempotency.get_or_create_job` owns it, and this module
reports what it decided.

**Resolving what to analyse.** A job's ``commit_sha`` is a ``String(40)`` column, so the
route resolves a branch or tag to a real sha through the GitHub App when it can. When the
App is not configured -- a supported mode, build-contract section 15 -- it passes the ref
through instead: :func:`codelens_analyzer.git.repo.GitRepo.checkout` accepts "commit SHA,
branch or tag", so a credential-less deployment still indexes ``main`` correctly. Refs too
long for the column are rejected with a message telling the caller to pin a ``sha``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, Final

from fastapi import APIRouter, Body, status

from app.api.deps import CurrentUser, OrgDep, RepoDep, SessionDep
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.models.enums import JobType
from app.repositories import JobRepo, VersionRepo
from app.schemas.analysis import AnalyzeRequest, JobRead
from app.schemas.version import RepositoryVersionRead
from app.workers.idempotency import get_or_create_job
from app.workers.tasks import dispatch_job

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.analysis_job import AnalysisJob
    from app.models.repository import Repository

__all__ = ["MAX_COMMIT_SHA_LENGTH", "enqueue_job", "router"]

logger = get_logger(__name__)

router = APIRouter()

#: Width of ``analysis_jobs.commit_sha``. A ref longer than this cannot be stored, so it
#: is rejected up front rather than truncated into a revision that means something else.
MAX_COMMIT_SHA_LENGTH: Final[int] = 40

#: A commit sha: 7..40 hexadecimal characters.
_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{7,40}$")


# ======================================================================================
# Enqueue
# ======================================================================================


@router.post(
    "/repositories/{repository_id}/analyze",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Index a repository (asynchronous)",
    responses={
        202: {"description": "Job accepted -- a new one, or the existing one for this commit."},
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such repository in the caller's organization."},
        409: {"description": "The repository is disconnected or has analysis disabled."},
        422: {"description": "The ref is unusable as a commit reference."},
    },
)
def analyze_repository(
    repository: RepoDep,
    db: SessionDep,
    user: CurrentUser,
    body: Annotated[AnalyzeRequest | None, Body(description="Optional; defaults apply.")] = None,
) -> JobRead:
    """Queue an index of one commit of the repository and return the job.

    Always **202**: the work happens in a Celery worker, and the response is the job to
    follow -- poll ``GET /jobs/{job_id}`` or stream ``GET /jobs/{job_id}/events``.

    What gets indexed, in order of precedence: ``sha`` (an explicit 7-40 character commit
    id), then ``ref`` resolved through the GitHub App, then the repository's default
    branch. Without App credentials the ref itself is handed to the worker, which git
    resolves at checkout time.

    **Repeating this request does not queue a second index** (ADR-0007). The job is keyed
    by ``sha256(job_type, repository_id, commit_sha, base_sha)``, so:

    * a job that is queued or mid-flight is returned unchanged -- the answer to
      "analyse this again" is "it is being analysed";
    * a **completed** job is returned unchanged, because its answer already exists;
    * a **failed** job is reset to ``queued`` and re-dispatched -- that is the retry;
    * ``{"force": true}`` mints a genuinely new job under a distinct key, leaving the
      original run on disk so the history of what CodeLens said about a commit survives.

    The response is identical whether the job was created or deduplicated; ``status``,
    ``attempt`` and ``progress`` tell you which happened.

    Requires: any authenticated, active member of the owning organization. The repository
    must be connected (``is_active``) and have ``analysis_enabled`` set -- the same two
    switches the webhook path honours.
    """
    request = body or AnalyzeRequest()
    _require_analysable(repository)
    commit_sha = _resolve_commit(repository, request)

    job, created = get_or_create_job(
        db,
        job_type=JobType.REPOSITORY_INDEX,
        repository=repository,
        commit_sha=commit_sha,
        force=request.force,
    )
    # Commit before dispatching: the worker must never be able to pick up a row that is
    # not yet durable (app.workers.idempotency, module docstring).
    db.commit()

    if created:
        enqueue_job(db, job)

    logger.info(
        "repository_analyze_requested",
        repository_id=str(repository.id),
        user_id=str(user.id),
        job_id=str(job.id),
        commit_sha=commit_sha,
        created=created,
        forced=request.force,
        status=job.status.value,
    )
    return JobRead.model_validate(job)


# ======================================================================================
# Latest snapshot
# ======================================================================================


@router.get(
    "/repositories/{repository_id}/analysis",
    response_model=RepositoryVersionRead,
    summary="Get the latest indexed snapshot",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such repository, or it has never been indexed."},
    },
)
def get_latest_analysis(
    repository: RepoDep,
    organization: OrgDep,
    db: SessionDep,
) -> RepositoryVersionRead:
    """Return the newest repository version whose index actually completed.

    "Completed" is strict: only a version in status ``indexed`` is eligible, so a running
    or failed index never masquerades as the current snapshot. This is the version every
    read-only view -- graph, symbols, files, search, hotspots -- is served from.

    **404** when the repository has never been indexed. That is a real absence, not a
    degraded response: there is no snapshot to describe, and the client's next step is
    ``POST /repositories/{repository_id}/analyze``.

    Requires: any authenticated, active member of the owning organization.
    """
    version = VersionRepo(db).latest_indexed(repository.id, organization_id=organization.id)
    if version is None:
        raise NotFoundError(
            f"{repository.full_name} has not been indexed yet.",
            code="not_indexed",
            details={"resource": "RepositoryVersion", "repository_id": str(repository.id)},
        )
    return RepositoryVersionRead.model_validate(version)


# ======================================================================================
# Helpers
# ======================================================================================


def enqueue_job(db: Session, job: AnalysisJob) -> str | None:
    """Dispatch a committed job to Celery and record the broker task id.

    Shared by this module and ``app.api.v1.jobs`` so the enqueue path -- ordering,
    failure handling and the ``celery_task_id`` write-back -- exists exactly once.

    A broker outage is **not** allowed to fail the request. The job row is already
    committed, so the honest answer is still 202: ``codelens.reap_stale_jobs`` requeues
    anything that has sat untouched, and the caller's poll shows it as ``queued``
    meanwhile. Raising here would report a failure for work that is, in fact, recorded.

    Args:
        db: The request session, **already committed** past the job insert.
        job: The queued job to dispatch.

    Returns:
        The Celery task id, or ``None`` when the broker could not be reached.
    """
    try:
        task_id = dispatch_job(job)
    except Exception as exc:  # noqa: BLE001 - a broker outage must not lose a durable job
        logger.error(
            "job_dispatch_failed",
            job_id=str(job.id),
            repository_id=str(job.repository_id),
            job_type=job.job_type.value,
            error=str(exc),
        )
        return None

    if task_id:
        JobRepo(db).update(job, celery_task_id=task_id)
        db.commit()
    return task_id


def _require_analysable(repository: Repository) -> None:
    """Reject repositories that are switched off, naming the switch to flip.

    Both flags mean "do not analyse this", and both are honoured on the webhook path
    (``app.services.github.webhook``). Honouring them here too keeps a manual request and
    an automatic one from disagreeing about whether a repository is in scope.

    Args:
        repository: The repository the caller asked to analyse.

    Raises:
        ConflictError: 409 ``repository_inactive`` or ``analysis_disabled``.
    """
    if not repository.is_active:
        raise ConflictError(
            f"{repository.full_name} is disconnected. Reconnect it before analysing.",
            code="repository_inactive",
            details={"repository_id": str(repository.id)},
        )
    if not repository.analysis_enabled:
        raise ConflictError(
            f"Analysis is disabled for {repository.full_name}. "
            "PATCH the repository with analysis_enabled: true to re-enable it.",
            code="analysis_disabled",
            details={"repository_id": str(repository.id)},
        )


def _resolve_commit(repository: Repository, request: AnalyzeRequest) -> str:
    """Decide which revision the index job should run against.

    Args:
        repository: The repository being indexed.
        request: The parsed request body.

    Returns:
        A commit sha, or -- when no GitHub credentials are available to resolve one -- the
        ref itself, which git resolves at checkout.

    Raises:
        ValidationError: ``sha`` is not a commit id, or the ref is too long to store in
            ``analysis_jobs.commit_sha``.
    """
    if request.sha:
        candidate = request.sha.strip().lower()
        if not _SHA_RE.match(candidate):
            raise ValidationError(
                "sha must be 7 to 40 hexadecimal characters; pass a branch or tag as 'ref'.",
                details={"sha": request.sha},
            )
        return candidate

    ref = (request.ref or repository.default_branch or "HEAD").strip()
    resolved = _resolve_ref_via_github(repository, ref)
    if resolved is not None:
        return resolved

    if len(ref) > MAX_COMMIT_SHA_LENGTH:
        raise ValidationError(
            f"'{ref}' is longer than {MAX_COMMIT_SHA_LENGTH} characters and could not be "
            "resolved to a commit. Pass an explicit 'sha' instead.",
            details={"ref": ref, "max_length": MAX_COMMIT_SHA_LENGTH},
        )
    return ref


def _resolve_ref_via_github(repository: Repository, ref: str) -> str | None:
    """Resolve a branch or tag to a commit sha through the GitHub App.

    Returns ``None`` -- never raises -- whenever GitHub cannot answer: no installation, no
    App credentials, an API failure, or an unknown ref. Every one of those is a case where
    handing the ref to git is a better outcome than a 502 (build-contract section 15).

    Args:
        repository: The repository whose installation is used to authenticate.
        ref: Branch or tag name.

    Returns:
        The full commit sha, or ``None``.
    """
    installation = repository.installation
    installation_id = getattr(installation, "installation_id", None)
    if not installation_id:
        return None

    from app.services.github import get_app_auth

    auth = get_app_auth()
    if not auth.is_configured():
        return None

    try:
        with auth.installation_client(int(installation_id)) as client:
            commits = client.list_commits(repository.owner, repository.name, sha=ref, per_page=1)
    except Exception as exc:  # noqa: BLE001 - falling back to the ref beats failing the request
        logger.warning(
            "analyze_ref_resolution_failed",
            repository_id=str(repository.id),
            ref=ref,
            error=str(exc),
        )
        return None

    sha = str(commits[0].get("sha") or "").strip().lower() if commits else ""
    if not _SHA_RE.match(sha):
        return None
    logger.debug("analyze_ref_resolved", repository_id=str(repository.id), ref=ref, sha=sha[:12])
    return sha
