"""Request-scoped FastAPI dependencies: authentication, tenancy, resource resolution.

This module is the security boundary of the HTTP layer.  Route modules never look a
resource up themselves -- they declare one of the ``get_*_for_user`` dependencies (or
its ``Annotated`` alias) and receive an entity that is *already proven* to belong to
the caller's organization.

**Tenant isolation (ADR-0014).**  An id that names a resource owned by another
organization resolves to **404 Not Found, never 403 Forbidden**.  A 403 would confirm
that the id exists, which turns any of these endpoints into an oracle an attacker can
walk to enumerate other tenants' repositories, pull requests and jobs.  "Absent" and
"forbidden" are therefore deliberately indistinguishable, and the underlying
``*Repo.get_for_org`` queries filter by ``organization_id`` in SQL rather than loading
a row and comparing afterwards.

**Why ``def`` and not ``async def``.**  Every dependency here touches the synchronous
SQLAlchemy session, so all of them are plain ``def`` and Starlette runs them in a
threadpool (build-contract section 0).  Declaring one ``async def`` would block the
event loop for the duration of its queries.

**Where the errors come from.**  Nothing here raises ``HTTPException``; every failure
is a :class:`~app.core.errors.CodeLensError` subclass, which the handlers registered
in ``app.main`` render as ``{"error": {"code", "message", "details"}}``.

Typical route::

    from app.api.deps import CurrentUser, PaginationDep, RepoDep, SessionDep


    @router.get("/repositories/{repository_id}/hotspots")
    def list_hotspots(repository: RepoDep, db: SessionDep) -> list[HotspotRead]:
        # List the repository's churn/complexity hotspots. Requires: any member.
        ...

Note the path placeholder: it must be spelled ``{repository_id}`` (not ``{id}``),
because FastAPI matches a dependency's path parameter by **name**.  The runtime URL is
identical either way -- only the OpenAPI parameter name differs.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Annotated, Final

from fastapi import Depends, Path, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import AuthError, NotFoundError, PermissionDeniedError
from app.core.logging import get_logger
from app.core.security import decode_token
from app.models import (
    AnalysisJob,
    Conversation,
    Organization,
    PullRequest,
    Repository,
    User,
    UserRole,
)
from app.repositories import (
    ConversationRepo,
    JobRepo,
    OrganizationRepo,
    PullRequestRepo,
    RepositoryRepo,
    UserRepo,
)
from app.schemas.common import PaginationParams

__all__ = [
    "BEARER_SCHEME_NAME",
    "ROLE_RANK",
    "AdminUser",
    "ConversationDep",
    "CurrentUser",
    "JobDep",
    "OrgDep",
    "OwnerUser",
    "PRDep",
    "PaginationDep",
    "RepoDep",
    "SessionDep",
    "bearer_scheme",
    "get_conversation_for_user",
    "get_current_active_user",
    "get_current_user",
    "get_job_for_user",
    "get_organization",
    "get_pull_request_for_user",
    "get_repository_for_user",
    "require_role",
]

logger = get_logger(__name__)

#: OpenAPI name of the security scheme, shown in the Swagger "Authorize" dialog.
BEARER_SCHEME_NAME: Final[str] = "BearerAuth"

#: Privilege ordering for :func:`require_role`.  A higher rank subsumes every lower one.
ROLE_RANK: Final[dict[UserRole, int]] = {
    UserRole.MEMBER: 0,
    UserRole.ADMIN: 1,
    UserRole.OWNER: 2,
}

#: Extracts ``Authorization: Bearer <jwt>``.
#:
#: ``auto_error=False`` is deliberate: FastAPI's built-in error would be a bare
#: ``HTTPException(403)`` carrying a ``{"detail": ...}`` body, which is both the wrong
#: status and the wrong shape.  Returning ``None`` instead lets
#: :func:`get_current_user` raise :class:`~app.core.errors.AuthError`, so a missing
#: token produces the same 401 envelope as an expired one.
#:
#: ``HTTPBearer`` rather than ``OAuth2PasswordBearer`` because ``POST /auth/login``
#: takes a JSON body, not the form encoding the OAuth2 password flow would post from
#: the Swagger UI (build-contract section 5, ``docs/api.md`` section 2).
bearer_scheme = HTTPBearer(
    scheme_name=BEARER_SCHEME_NAME,
    description="JWT access token from `POST /auth/login` or `POST /auth/register`.",
    auto_error=False,
)


# =================================================================== authentication ==


def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    db: SessionDep,
) -> User:
    """Resolve the bearer token to the :class:`~app.models.user.User` that owns it.

    Decodes and verifies the HS256 access token with
    :func:`app.core.security.decode_token` (signature, issuer, ``exp``, ``type``), then
    loads the user named by the ``sub`` claim.

    The resolved user is stashed on ``request.state.user`` so that
    :func:`app.core.rate_limit.rate_limit` buckets by user id instead of client IP --
    which only works if this dependency is listed **before** the limiter in a route's
    ``dependencies=[...]``.

    Args:
        request: The in-flight request; used to publish ``request.state.user``.
        credentials: Parsed ``Authorization`` header, or ``None`` when the header is
            absent or does not use the ``Bearer`` scheme.
        db: Request-scoped session.

    Returns:
        The authenticated user, whether or not the account is active -- use
        :func:`get_current_active_user` for the check most routes want.

    Raises:
        AuthError: 401. ``code`` is ``token_missing`` (no bearer header),
            ``token_expired``, ``token_invalid`` (bad signature, wrong issuer, wrong
            token type, or an unparseable ``sub``), or ``user_not_found`` (the token
            verifies but the account has since been deleted).
    """
    if credentials is None or not credentials.credentials.strip():
        raise AuthError("Missing bearer token.", code="token_missing")

    claims = decode_token(credentials.credentials)

    try:
        user_id = uuid.UUID(str(claims.get("sub")))
    except (TypeError, ValueError) as exc:
        raise AuthError("Authentication token is invalid.", code="token_invalid") from exc

    user = UserRepo(db).get(user_id)
    if user is None:
        logger.warning("auth_user_not_found", user_id=str(user_id))
        raise AuthError(
            "The account this token belongs to no longer exists.",
            code="user_not_found",
        )

    request.state.user = user
    request.state.organization_id = user.organization_id
    return user


def get_current_active_user(user: Annotated[User, Depends(get_current_user)]) -> User:
    """Return the authenticated user, rejecting deactivated accounts.

    This is the dependency virtually every authenticated route wants; it is what the
    :data:`CurrentUser` alias resolves to.

    A deactivated account fails with **403**, not 401: the credentials presented are
    genuine and unexpired, so re-authenticating would not help, and 403 is exactly
    "authenticated but not allowed".  Clients should surface the message rather than
    bouncing the user through the login flow.

    Args:
        user: The user resolved by :func:`get_current_user`.

    Returns:
        The active user.

    Raises:
        PermissionDeniedError: 403 ``user_inactive`` -- the account is deactivated.
    """
    if not user.is_active:
        logger.warning("auth_user_inactive", user_id=str(user.id))
        raise PermissionDeniedError(
            "This account has been deactivated.",
            code="user_inactive",
            details={"user_id": str(user.id)},
        )
    return user


def get_organization(user: CurrentUser, db: SessionDep) -> Organization:
    """Return the caller's organization -- the tenant every scoped query filters on.

    Args:
        user: The active caller.
        db: Request-scoped session.

    Returns:
        The :class:`~app.models.organization.Organization` the caller belongs to.

    Raises:
        NotFoundError: 404 -- the organization row is gone.  ``users.organization_id``
            is ``NOT NULL`` with ``ON DELETE CASCADE``, so this is unreachable in a
            consistent database; it is checked rather than assumed because every
            tenant filter downstream depends on the value.
    """
    organization = OrganizationRepo(db).get(user.organization_id)
    if organization is None:
        logger.error(
            "organization_missing_for_user",
            user_id=str(user.id),
            organization_id=str(user.organization_id),
        )
        raise NotFoundError(
            "Organization not found",
            details={"resource": "Organization", "id": str(user.organization_id)},
        )
    return organization


# ==================================================================== authorization ==


def require_role(
    *roles: UserRole | str,
    exact: bool = False,
) -> Callable[[User], User]:
    """Build a dependency that admits only callers holding a sufficient role.

    Roles are **ranked** -- ``OWNER`` (2) > ``ADMIN`` (1) > ``MEMBER`` (0), see
    :data:`ROLE_RANK` -- so the arguments name the *minimum* acceptable role and any
    stronger role passes too.  ``require_role(UserRole.ADMIN)`` therefore admits admins
    and owners but not members, which is almost always what a route means.  Pass
    ``exact=True`` for literal membership instead, for the rare case where a higher
    role must *not* substitute.

    Because the returned callable depends on :func:`get_current_active_user`, it both
    authenticates and authorizes; a route needs no separate ``CurrentUser`` parameter
    unless it wants the object.

    Usage -- as an annotated parameter when the user object is needed::

        @router.delete("/repositories/{repository_id}", status_code=204)
        def delete_repository(
            repository: RepoDep,
            actor: Annotated[User, Depends(require_role(UserRole.ADMIN))],
            db: SessionDep,
        ) -> None: ...

    ...or as a bare guard when it is not::

        @router.post("/settings", dependencies=[Depends(require_role(UserRole.OWNER))])

    Args:
        *roles: One or more :class:`~app.models.enums.UserRole` members, or their
            string values (``"owner"``, ``"admin"``, ``"member"``).  Passing none means
            "any authenticated, active user".
        exact: Require the caller's role to be one of ``roles`` literally, disabling
            the rank-based hierarchy.

    Returns:
        A FastAPI dependency callable returning the authorized
        :class:`~app.models.user.User`.

    Raises:
        ValueError: At factory time (import/registration), when an argument is not a
            valid role -- a programming error, surfaced before the app serves traffic.
        PermissionDeniedError: From the returned dependency, 403 ``permission_denied``
            when the caller's role is insufficient.
    """
    required: tuple[UserRole, ...] = tuple(_coerce_role(role) for role in roles)
    minimum_rank = min((ROLE_RANK[role] for role in required), default=0)
    required_values = [role.value for role in required]

    def dependency(user: Annotated[User, Depends(get_current_active_user)]) -> User:
        """Authorize the caller against the roles captured by ``require_role``."""
        if not required:
            return user

        actual = _coerce_role(user.role)
        permitted = actual in required if exact else ROLE_RANK[actual] >= minimum_rank
        if not permitted:
            logger.info(
                "authorization_denied",
                user_id=str(user.id),
                role=actual.value,
                required=required_values,
                exact=exact,
            )
            raise PermissionDeniedError(
                "This action requires one of the following roles: "
                + ", ".join(required_values)
                + ".",
                details={"required_roles": required_values, "role": actual.value},
            )
        return user

    return dependency


def _coerce_role(value: UserRole | str) -> UserRole:
    """Normalise a role supplied as an enum member or as its string value.

    Args:
        value: A :class:`~app.models.enums.UserRole`, or one of its string values.

    Returns:
        The matching enum member.

    Raises:
        ValueError: The value names no known role.
    """
    if isinstance(value, UserRole):
        return value
    try:
        return UserRole(str(value).lower())
    except ValueError as exc:
        valid = ", ".join(role.value for role in UserRole)
        raise ValueError(f"Unknown role {value!r}; expected one of: {valid}") from exc


# =============================================================== tenant-scoped reads ==


def get_repository_for_user(
    repository_id: Annotated[uuid.UUID, Path(description="Repository id.")],
    db: SessionDep,
    organization: OrgDep,
) -> Repository:
    """Load the repository named in the path, scoped to the caller's organization.

    Requires: any authenticated, active member of the owning organization.

    Mount this on paths spelled ``/repositories/{repository_id}/...`` -- FastAPI binds
    a dependency's path parameter by name, so ``{id}`` would silently demote
    ``repository_id`` to a query parameter and the route would answer 422.

    Args:
        repository_id: Path parameter.
        db: Request-scoped session.
        organization: The caller's tenant.

    Returns:
        The repository, active or not (routes that need it enabled check
        ``repository.is_active`` themselves -- reactivating one must stay reachable).

    Raises:
        NotFoundError: 404 -- no such repository, **or** it belongs to another
            organization.  The two are indistinguishable by design (ADR-0014).
    """
    return RepositoryRepo(db).get_or_404_for_org(repository_id, organization.id)


def get_pull_request_for_user(
    pull_request_id: Annotated[uuid.UUID, Path(description="Pull request id.")],
    db: SessionDep,
    organization: OrgDep,
) -> PullRequest:
    """Load the pull request named in the path, scoped to the caller's organization.

    Requires: any authenticated, active member of the owning organization.

    Tenancy is enforced by joining through ``repositories`` -- pull requests carry no
    ``organization_id`` of their own, and the id in the URL is never trusted on its
    own.  Path placeholder: ``{pull_request_id}``.

    Args:
        pull_request_id: Path parameter.
        db: Request-scoped session.
        organization: The caller's tenant.

    Returns:
        The pull request.

    Raises:
        NotFoundError: 404 -- no such pull request, or its repository belongs to
            another organization (404 rather than 403, see the module docstring).
    """
    pull_request = PullRequestRepo(db).get_for_org(pull_request_id, organization.id)
    if pull_request is None:
        raise NotFoundError(
            "Pull request not found",
            details={"resource": "PullRequest", "id": str(pull_request_id)},
        )
    return pull_request


def get_job_for_user(
    job_id: Annotated[uuid.UUID, Path(description="Analysis job id.")],
    db: SessionDep,
    organization: OrgDep,
) -> AnalysisJob:
    """Load the analysis job named in the path, scoped to the caller's organization.

    Requires: any authenticated, active member of the owning organization.

    Backs ``GET /jobs/{job_id}``, ``GET /jobs/{job_id}/events`` and
    ``POST /jobs/{job_id}/retry``; tenancy is enforced by joining through
    ``repositories``.  Path placeholder: ``{job_id}``.

    Note:
        The SSE endpoint must not hold this session (or the job object) for the life of
        the stream -- resolve the job, keep ``job.id``, let the request session close,
        and open a short-lived one per poll.

    Args:
        job_id: Path parameter.
        db: Request-scoped session.
        organization: The caller's tenant.

    Returns:
        The analysis job.

    Raises:
        NotFoundError: 404 -- no such job, or it belongs to another organization.
    """
    job = JobRepo(db).get_for_org(job_id, organization.id)
    if job is None:
        raise NotFoundError(
            "Job not found",
            details={"resource": "AnalysisJob", "id": str(job_id)},
        )
    return job


def get_conversation_for_user(
    conversation_id: Annotated[uuid.UUID, Path(description="Conversation id.")],
    db: SessionDep,
    organization: OrgDep,
) -> Conversation:
    """Load the assistant conversation named in the path, scoped to the organization.

    Requires: any authenticated, active member of the owning organization.

    Scoping is **organization-wide, not per-user**: ``conversations.user_id`` is
    nullable (a conversation can be opened by a webhook-driven analysis with no human
    author), and colleagues sharing a repository are meant to read each other's
    threads.  A route that wants a private view should additionally compare
    ``conversation.user_id`` with the caller's id.  Path placeholder:
    ``{conversation_id}``.

    Args:
        conversation_id: Path parameter.
        db: Request-scoped session.
        organization: The caller's tenant.

    Returns:
        The conversation.

    Raises:
        NotFoundError: 404 -- no such conversation, or its repository belongs to
            another organization.
    """
    conversation = ConversationRepo(db).get_for_org(conversation_id, organization.id)
    if conversation is None:
        raise NotFoundError(
            "Conversation not found",
            details={"resource": "Conversation", "id": str(conversation_id)},
        )
    return conversation


# ========================================================== annotated route aliases ==
#
# Defined last so they can reference the callables above.  Annotations elsewhere in
# this module are strings (``from __future__ import annotations``) and are resolved by
# FastAPI at route-registration time, long after the module finishes importing, so the
# forward references in the signatures above are safe.

#: Request-scoped SQLAlchemy session.  A route holding this must be ``def``.
SessionDep = Annotated[Session, Depends(get_db)]

#: The authenticated, active caller.  The default identity dependency.
CurrentUser = Annotated[User, Depends(get_current_active_user)]

#: The caller's organization -- the tenant boundary for every scoped query.
OrgDep = Annotated[Organization, Depends(get_organization)]

#: A repository proven to belong to the caller's org. Path: ``{repository_id}``.
RepoDep = Annotated[Repository, Depends(get_repository_for_user)]

#: A pull request proven to belong to the caller's org. Path: ``{pull_request_id}``.
PRDep = Annotated[PullRequest, Depends(get_pull_request_for_user)]

#: An analysis job proven to belong to the caller's org. Path: ``{job_id}``.
JobDep = Annotated[AnalysisJob, Depends(get_job_for_user)]

#: A conversation proven to belong to the caller's org. Path: ``{conversation_id}``.
ConversationDep = Annotated[Conversation, Depends(get_conversation_for_user)]

#: ``?page=1&page_size=20`` (``page_size`` capped at 100), validated by Pydantic.
PaginationDep = Annotated[PaginationParams, Depends()]

#: An active caller holding ``admin`` or ``owner``.
AdminUser = Annotated[User, Depends(require_role(UserRole.ADMIN))]

#: An active caller holding ``owner``.
OwnerUser = Annotated[User, Depends(require_role(UserRole.OWNER))]
