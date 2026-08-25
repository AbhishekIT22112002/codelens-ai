"""Blast radius: what breaks if I change this symbol?

This is the endpoint the whole product is built around, and it is one computation exposed
at two URLs -- ``POST /impact-analysis`` (repository named in the body) and
``POST /repositories/{repository_id}/impact-analysis`` (repository named in the path).
Both are documented in ``docs/api.md``; both call :func:`_run_impact_analysis`, so there is
exactly one implementation to be right about.

The direction that matters
--------------------------
A dependency edge runs **from the dependent to the dependency** (caller -> callee,
importer -> imported, subclass -> superclass). "What breaks if I change X" is therefore a
walk over X's **predecessors** -- backwards along the edges -- which is what
:func:`~app.services.analysis.impact.compute_impact_for_symbol` performs via
``RelationshipRepo.dependents``. Inverting that would answer a completely different
question ("what does X use?") while looking entirely plausible, so the service reports both
directions separately: ``dependents`` is the blast radius, ``dependencies`` is what the
root itself relies on -- the "can I refactor this?" half of the question.

Bounds
------
``max_depth`` is validated at 1..10 by :class:`~app.schemas.impact.ImpactAnalysisRequest`
and clamped again by the recursive CTE; the traversal returns at most
:data:`IMPACT_NODE_LIMIT` distinct symbols per direction. A blast radius of 50 000 nodes is
not an answer a reviewer can use, and an unbounded walk of a large repository would be a
denial of service against our own API. When a bound cuts the walk short,
``graph.truncated`` is ``true`` and every count in the response is a lower bound.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter

from app.api.deps import OrgDep, RepoDep, SessionDep
from app.api.v1.graph import require_read_version
from app.core.errors import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.repositories import DEFAULT_NODE_LIMIT, RepositoryRepo
from app.schemas.impact import ImpactAnalysisRequest, ImpactAnalysisResult
from app.services.analysis.impact import compute_impact_for_symbol

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.repository import Repository

__all__ = ["IMPACT_NODE_LIMIT", "router"]

logger = get_logger(__name__)

router = APIRouter()

#: Distinct symbols one traversal may return, per direction. Matches the graph layer's
#: default (:data:`app.repositories.relationship.DEFAULT_NODE_LIMIT`); the request schema
#: deliberately exposes no ``limit``, because the depth bound is the knob that changes the
#: *answer* and this one only protects the database.
IMPACT_NODE_LIMIT = DEFAULT_NODE_LIMIT


def _run_impact_analysis(
    db: Session,
    repository: Repository,
    request: ImpactAnalysisRequest,
) -> ImpactAnalysisResult:
    """Compute one blast radius and persist it, for a repository already tenant-checked.

    The single implementation behind both routes.

    Args:
        db: Request-scoped session. Committed here, because the service records the
            analysis in ``impact_analyses`` so the page can be reopened without
            recomputing the walk, and ``get_db`` never commits on a route's behalf.
        repository: A repository proven to belong to the caller's organization.
        request: The validated body. ``symbol_id`` or ``qualified_name`` locates the root;
            the schema's own validator guarantees at least one is present.

    Returns:
        The populated :class:`~app.schemas.impact.ImpactAnalysisResult`.

    Raises:
        NotFoundError: 404 -- the repository has never been indexed, or no symbol in its
            index matches the requested root.
    """
    version = require_read_version(db, repository)

    result = compute_impact_for_symbol(
        db,
        version,
        symbol_id=request.symbol_id,
        qualified_name=request.qualified_name,
        max_depth=request.max_depth,
        relationship_types=request.relationship_types,
        limit=IMPACT_NODE_LIMIT,
        persist=True,
    )

    # The service returns an empty root rather than raising, so that a worker can carry on
    # with a zeroed result. An interactive request, though, asked about a specific symbol:
    # "we could not find it" is a 404, not a blast radius of zero.
    if not result.root.id:
        raise NotFoundError(
            "No symbol in this repository's index matches that root.",
            details={
                "resource": "Symbol",
                "repository_id": str(repository.id),
                "symbol_id": str(request.symbol_id) if request.symbol_id else None,
                "qualified_name": request.qualified_name,
            },
        )

    db.commit()
    logger.info(
        "impact.analysed",
        repository_id=str(repository.id),
        repository_version_id=str(version.id),
        root=result.root.qualified_name,
        max_depth=request.max_depth,
        direct_dependents=result.direct_dependents,
        indirect_dependents=result.indirect_dependents,
        blast_radius=result.blast_radius,
        risk_level=result.risk_level.value,
        truncated=result.graph.truncated,
    )
    return result


@router.post(
    "/impact-analysis",
    response_model=ImpactAnalysisResult,
    summary="Blast radius of one symbol",
    responses={
        404: {
            "description": (
                "Unknown repository, a repository belonging to another organization, "
                "one that has never been indexed, or no symbol matching the root."
            )
        },
        403: {"description": "The account is deactivated."},
        422: {"description": "Neither `symbol_id` nor `qualified_name` was supplied."},
    },
)
def analyse_impact(
    db: SessionDep,
    organization: OrgDep,
    body: ImpactAnalysisRequest,
) -> ImpactAnalysisResult:
    """Answer "what breaks if I change this?" for a symbol named in the body.

    Identify the root by `symbol_id` or by `qualified_name` (a bare name, or a full
    `path::Qualified.name` node id, which is what disambiguates two files that both define
    `Config.load`). The response carries:

    * `direct_dependents` / `indirect_dependents` -- symbols one hop away, and two or more;
    * `files_affected`, `apis_affected`, `tests_affected` -- endpoints are weighted double
      in `blast_radius` because breaking a route is somebody else's outage;
    * `dependents` and `dependencies` -- the reached symbols in each direction;
    * `endpoints` and `tests` -- the affected routes and the tests that cover the root;
    * `cycles` -- dependency cycles inside the impacted neighbourhood;
    * `graph` -- a renderable sub-graph with `is_changed` / `is_impacted` / `depth` already
      set, and each edge's resolver `confidence` (1.0 for a same-file resolution, 0.6 for a
      unique-name guess), which is how far to trust that edge.

    `repository_id` is resolved against the caller's organization, so a repository owned by
    another tenant is reported as absent rather than forbidden.

    Requires: any active member of the repository's organization.
    """
    repository = RepositoryRepo(db).get_or_404_for_org(body.repository_id, organization.id)
    return _run_impact_analysis(db, repository, body)


@router.post(
    "/repositories/{repository_id}/impact-analysis",
    response_model=ImpactAnalysisResult,
    summary="Blast radius of one symbol in this repository",
    responses={
        404: {
            "description": (
                "Unknown repository, one that has never been indexed, or no symbol "
                "matching the root."
            )
        },
        403: {"description": "The account is deactivated."},
        422: {
            "description": (
                "Neither `symbol_id` nor `qualified_name` was supplied, or the body's "
                "`repository_id` contradicts the path."
            )
        },
    },
)
def analyse_repository_impact(
    repository: RepoDep,
    db: SessionDep,
    body: ImpactAnalysisRequest,
) -> ImpactAnalysisResult:
    """Repository-scoped form of `POST /impact-analysis`, with identical behaviour.

    The repository comes from the path and is resolved through the caller's organization
    before the body is looked at. `repository_id` is still required by the schema and must
    match the path; a mismatch is a client bug and is rejected with 422 rather than being
    silently resolved one way or the other.

    See `POST /impact-analysis` for the full description of the response.

    Requires: any active member of the repository's organization.
    """
    if body.repository_id != repository.id:
        raise ValidationError(
            "The body's 'repository_id' does not match the repository in the path.",
            code="repository_id_mismatch",
            details={
                "path_repository_id": str(repository.id),
                "body_repository_id": str(body.repository_id),
            },
        )
    return _run_impact_analysis(db, repository, body)
