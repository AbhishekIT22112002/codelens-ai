"""GitHub App installation: the install URL, the callback, and installation management.

The whole GitHub integration is optional (build-contract section 15). With the App block
of ``.env`` empty, everything here answers **503 ``github_not_configured``** with a
message naming the missing variables, and the rest of the product keeps working —
repositories connected from a public clone URL still index, graph and analyse. That is a
supported mode, not a broken one (``docs/github-app.md``).

**How the tenant survives the round trip.** ``GET /github/callback`` is a browser
navigation initiated by *GitHub*, so it carries no ``Authorization`` header: there is no
``CurrentUser`` to scope the write to. The binding instead rides inside the signed
``state`` token that ``GET /github/install`` minted for the authenticated caller. That
token is an HS256 JWT with a 10-minute TTL (:data:`app.core.security.OAUTH_STATE_TTL_SECONDS`)
carrying the organization id, so it is simultaneously the CSRF nonce and the capability
that says *which* tenant this installation attaches to. A callback with a missing,
forged, expired or wrong-typed state is rejected outright — it is never "best effort".

**The OAuth ``code`` is deliberately thrown away.** GitHub appends one when the App has
"Request user authorization (OAuth) during installation" enabled. CodeLens does not
exchange it, because the only thing it buys is a *user* access token, and CodeLens
stores no long-lived GitHub credential at all (ADR-0012, ``docs/security.md`` section 3):
every repository call is made with a short-lived per-installation token minted on demand
from the App private key. The code is never logged and never echoed into the redirect.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Final
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Path, Query, status
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select

from app.api.deps import AdminUser, CurrentUser, OrgDep, SessionDep
from app.core.config import settings
from app.core.errors import AuthError, ExternalServiceError, NotFoundError
from app.core.logging import get_logger
from app.core.security import generate_state_token, verify_state_token
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository
from app.models.user import User
from app.repositories.installation import InstallationRepo
from app.repositories.organization import OrganizationRepo
from app.schemas.github import (
    GitHubRepositorySummary,
    InstallationRead,
    InstallUrlResponse,
)
from app.schemas.repository import RepositoryRead
from app.services.github.app_auth import GitHubAppAuth
from app.services.github.client import GitHubClient
from app.services.github.installation_sync import sync_installation_repositories

__all__ = ["DEFAULT_POST_INSTALL_PATH", "router"]

logger = get_logger(__name__)

#: Upper bound on one "what could I import" listing. An installation granted access to
#: every repository in a large org can see thousands; the screen is for choosing, not for
#: paging through an inventory.
AVAILABLE_REPOSITORY_LIMIT: Final[int] = 500

router = APIRouter()

#: Where the dashboard lands after an install when the caller asked for nothing specific.
DEFAULT_POST_INSTALL_PATH: Final[str] = "/repositories"

#: Longest ``redirect_to`` accepted, so the signed state stays a sane size.
MAX_REDIRECT_PATH_LENGTH: Final[int] = 512

#: ``GET /app`` -> ``html_url``, memoised per App id. The App's slug never changes while
#: the process runs, and this saves a GitHub round trip on every ``GET /github/install``.
#: Only successes are cached: a transient failure must not pin the fallback URL forever.
_APP_HTML_URL_CACHE: dict[str, str] = {}


# ===================================================================== helpers ==


def _web_host(api_url: str) -> str:
    """Derive the web origin from a REST API root.

    ``https://api.github.com`` becomes ``https://github.com``; a GitHub Enterprise Server
    root such as ``https://ghe.example.com/api/v3`` becomes ``https://ghe.example.com``.
    Keeping this derived from ``GITHUB_API_URL`` rather than hardcoding ``github.com`` is
    what makes GHES a configuration change (build-contract section 13.1).

    Args:
        api_url: The configured REST API root.

    Returns:
        Scheme and host, with no trailing slash.
    """
    parts = urlsplit(str(api_url or "").strip() or "https://api.github.com")
    scheme = parts.scheme or "https"
    netloc = parts.netloc or "api.github.com"
    if netloc.startswith("api."):
        netloc = netloc[4:]
    return f"{scheme}://{netloc}"


def _safe_redirect_path(value: Any) -> str:
    """Reduce a caller-supplied post-install target to a safe same-origin path.

    Only a path *relative to the dashboard* is ever accepted. Anything else — an absolute
    URL, a scheme-relative ``//evil.example.com``, a backslash variant that some browsers
    normalise into one, or an over-long string — collapses to
    :data:`DEFAULT_POST_INSTALL_PATH`. Without this, ``?redirect_to=https://evil.example``
    would turn the callback into an open redirector wearing GitHub's brand, which is a
    ready-made phishing hop.

    Args:
        value: The requested target, from a query parameter or a decoded state token.

    Returns:
        A path beginning with a single ``/``.
    """
    candidate = str(value or "").strip()
    if (
        not candidate
        or len(candidate) > MAX_REDIRECT_PATH_LENGTH
        or not candidate.startswith("/")
        or candidate.startswith(("//", "/\\"))
    ):
        return DEFAULT_POST_INSTALL_PATH
    return candidate


def _frontend_redirect(path: str, **params: str) -> RedirectResponse:
    """Build the 302 back into the dashboard.

    Args:
        path: A validated same-origin path (see :func:`_safe_redirect_path`).
        **params: Query parameters describing the outcome. Never include the OAuth code,
            the state token, or anything else secret — this URL lands in the browser's
            history and in any intermediate access log.

    Returns:
        The redirect response.
    """
    base = f"{settings.frontend_url.rstrip('/')}{path}"
    query = urlencode({key: value for key, value in params.items() if value})
    target = f"{base}?{query}" if query else base
    return RedirectResponse(url=target, status_code=status.HTTP_302_FOUND)


def _not_configured() -> ExternalServiceError:
    """Return the documented 503 for a deployment with no GitHub App.

    Returns:
        An :class:`~app.core.errors.ExternalServiceError` carrying HTTP 503 and
        ``code="github_not_configured"`` (build-contract section 15). The message names
        the environment variables, because "the key file is not mounted inside the
        container" is the most common setup failure (``docs/github-app.md`` section 8).
    """
    return ExternalServiceError(
        "The GitHub App is not configured. Set GITHUB_APP_ID and either "
        "GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_PATH (and GITHUB_CLIENT_ID "
        "for the OAuth install flow). Repositories can still be connected from a "
        "public clone URL.",
        service="github",
        status_code=503,
        code="github_not_configured",
    )


def _app_html_url(auth: GitHubAppAuth) -> str | None:
    """Resolve the App's public page (``https://github.com/apps/<slug>``).

    The install URL is ``<html_url>/installations/new``, and the slug it contains exists
    nowhere in configuration — there is no ``GITHUB_APP_SLUG`` setting, only the numeric
    ``GITHUB_APP_ID``. So it is read once from ``GET /app`` (authenticated with the App
    JWT, which is the one call an App JWT is *for*) and memoised for the process.

    Args:
        auth: A configured :class:`~app.services.github.app_auth.GitHubAppAuth`.

    Returns:
        The App's ``html_url``, or ``None`` when GitHub could not be reached or answered
        without one. ``None`` is a signal to fall back to the OAuth authorize URL, never
        a reason to fail the request.
    """
    cache_key = str(settings.github_app_id).strip()
    cached = _APP_HTML_URL_CACHE.get(cache_key)
    if cached:
        return cached

    try:
        with GitHubClient(auth.app_jwt(), base_url=settings.github_api_url) as client:
            payload = client.get_json("/app")
    except ExternalServiceError as exc:
        # Not fatal: the caller falls back to the OAuth authorize URL, which needs only
        # the client id. Logged with the code, never with the JWT.
        logger.warning("github_app_metadata_unavailable", code=exc.code)
        return None

    html_url = str(payload.get("html_url") or "").strip() if isinstance(payload, dict) else ""
    if not html_url:
        logger.warning("github_app_metadata_incomplete")
        return None

    _APP_HTML_URL_CACHE[cache_key] = html_url
    logger.info("github_app_metadata_cached", html_url=html_url)
    return html_url


def _build_install_url(state: str) -> str:
    """Choose the best available "install this App" URL for this deployment.

    Preference order:

    1. ``<app html_url>/installations/new`` — the canonical installation page, resolved
       from ``GET /app`` (see :func:`_app_html_url`).
    2. ``<host>/login/oauth/authorize`` — the App's OAuth entry point, which needs only
       ``GITHUB_CLIENT_ID`` and prompts for installation when the App is not yet
       installed. This is the fallback when the App JWT path is unavailable.

    Args:
        state: The signed CSRF/tenant token to round-trip through GitHub.

    Returns:
        An absolute URL to send the browser to.

    Raises:
        ExternalServiceError: 503 ``github_not_configured`` when neither the App
            credentials nor the OAuth client id are present.
    """
    auth = GitHubAppAuth()
    if auth.is_configured():
        html_url = _app_html_url(auth)
        if html_url:
            return f"{html_url.rstrip('/')}/installations/new?{urlencode({'state': state})}"

    if settings.github_oauth_configured:
        query = urlencode(
            {
                "client_id": settings.github_client_id,
                "redirect_uri": settings.github_oauth_redirect_uri,
                "state": state,
            }
        )
        return f"{_web_host(settings.github_api_url)}/login/oauth/authorize?{query}"

    raise _not_configured()


def _resolve_installation(
    db: SessionDep,
    organization_id: uuid.UUID,
    installation_id: str,
) -> GitHubInstallation:
    """Resolve a path id to an installation owned by the caller's organization.

    Accepts **either** identifier, because both are natural to hold: the CodeLens
    ``github_installations.id`` UUID (what :class:`~app.schemas.github.InstallationRead`
    exposes as ``id``) or GitHub's numeric installation id (what a webhook carries and
    what the GitHub UI shows). Whichever arrives, the tenant filter is applied in SQL.

    There is no shared ``get_installation_for_user`` dependency in ``app.api.deps``, so
    this is the local equivalent — and it keeps the same 404-not-403 rule: an
    installation belonging to another organization is reported exactly as an absent one
    (ADR-0014), so the endpoint cannot be walked to discover which installation ids exist.

    Args:
        db: Request-scoped session.
        organization_id: The caller's tenant.
        installation_id: The raw path value.

    Returns:
        The installation.

    Raises:
        NotFoundError: 404 — unknown id, or an installation owned by another tenant.
    """
    installations = InstallationRepo(db)
    found: GitHubInstallation | None = None

    try:
        found = installations.get_for_org(uuid.UUID(installation_id.strip()), organization_id)
    except (ValueError, AttributeError):
        try:
            numeric = installations.get_by_installation_id(int(installation_id.strip()))
        except (TypeError, ValueError):
            numeric = None
        # Re-check the tenant in Python only because the lookup above is by a globally
        # unique GitHub id; a mismatch is reported as absence, exactly like the UUID path.
        if numeric is not None and numeric.organization_id == organization_id:
            found = numeric

    if found is None:
        raise NotFoundError(
            "Installation not found",
            details={"resource": "GitHubInstallation", "id": installation_id},
        )
    return found


# ====================================================================== routes ==


@router.get(
    "/github/install",
    response_model=InstallUrlResponse,
    summary="Get the GitHub App installation URL",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        503: {"description": "No GitHub App credentials are configured."},
    },
)
def install_url(
    user: CurrentUser,
    organization: OrgDep,
    redirect_to: Annotated[
        str | None,
        Query(
            max_length=MAX_REDIRECT_PATH_LENGTH,
            description="Dashboard path to land on afterwards, e.g. `/repositories`.",
        ),
    ] = None,
) -> InstallUrlResponse:
    """Return the URL that starts the GitHub App installation flow.

    Requires: any authenticated, active member of the organization.

    The URL carries a signed ``state`` token minted for *this* caller, holding the
    organization id, the user id and the validated post-install path. ``GET
    /github/callback`` verifies that token and takes the tenant from it — which is both
    the CSRF defence and the only way the unauthenticated callback can know which
    organization to attach the installation to. It expires in ten minutes, so a URL
    handed out here is not a durable capability.

    ``redirect_to`` is normalised to a same-origin path before it is signed
    (:func:`_safe_redirect_path`); an absolute URL is discarded rather than honoured, so
    this cannot be turned into an open redirect.

    Declared ``def``: resolving the App's slug may make one blocking call to GitHub, so
    the route belongs in the threadpool.

    Args:
        user: The authenticated caller, bound into the state token.
        organization: The caller's tenant, bound into the state token.
        redirect_to: Optional dashboard path to return to.

    Returns:
        ``{"url": "https://github.com/apps/<slug>/installations/new?state=..."}``.

    Raises:
        ExternalServiceError: 503 ``github_not_configured`` when neither the App
            credentials nor an OAuth client id are configured.
    """
    target = _safe_redirect_path(redirect_to)
    state = generate_state_token(
        {
            "organization_id": str(organization.id),
            "user_id": str(user.id),
            "redirect_to": target,
        }
    )
    url = _build_install_url(state)
    logger.info(
        "github_install_url_issued",
        organization_id=str(organization.id),
        user_id=str(user.id),
    )
    return InstallUrlResponse(url=url)


@router.get(
    "/github/callback",
    response_class=RedirectResponse,
    response_model=None,
    status_code=status.HTTP_302_FOUND,
    summary="GitHub installation callback (redirects to the dashboard)",
    responses={
        302: {"description": "Installation recorded; redirecting to the dashboard."},
        401: {"description": "The `state` token is missing, forged or expired."},
        503: {"description": "No GitHub App credentials are configured."},
    },
)
def install_callback(
    db: SessionDep,
    state: Annotated[
        str | None,
        Query(max_length=4096, description="The signed state token we issued."),
    ] = None,
    installation_id: Annotated[
        int | None,
        Query(ge=1, description="Numeric id of the installation GitHub just created."),
    ] = None,
    setup_action: Annotated[
        str | None,
        Query(max_length=32, description='One of "install", "update" or "request".'),
    ] = None,
    code: Annotated[
        str | None,
        Query(max_length=512, description="OAuth code. Accepted and discarded — see below."),
    ] = None,
) -> RedirectResponse:
    """Finish an installation started by ``GET /github/install`` and return to the app.

    Requires: no bearer token — GitHub redirects the browser here, so there is none. The
    signed ``state`` token stands in for it and is verified before anything is written.
    An absent, tampered, expired or wrong-typed state aborts the exchange with 401
    rather than falling back to any weaker check.

    What happens on the happy path: the state is verified, the organization it names is
    loaded, the installation is fetched from ``GET /app/installations/{id}`` with the App
    JWT (the payload GitHub returns is the authoritative account, permissions and
    repository-selection record — a callback query string carries none of that), the row
    is upserted **under the organization from the state**, the transaction is committed,
    and only then is ``codelens.sync_installation`` dispatched to fetch the full
    repository list. Committing before dispatching is mandatory: Redis is faster than a
    PostgreSQL commit, so a task enqueued first can start, fail to find its own row, and
    leave the installation looking empty.

    ``code`` is accepted so the signature matches what GitHub actually sends, and is then
    **dropped**: exchanging it would yield a user access token, and CodeLens stores no
    long-lived GitHub credential (ADR-0012). It is never logged and never appears in the
    redirect target.

    Declared ``def``: it writes through the synchronous session and makes a blocking
    GitHub call.

    Args:
        db: Request-scoped session.
        state: The signed token issued by ``GET /github/install``.
        installation_id: GitHub's numeric installation id, present after an install.
        setup_action: ``"install"``, ``"update"``, or ``"request"`` when the installer
            lacked permission and an owner must approve.
        code: OAuth exchange code; ignored.

    Returns:
        A 302 into the dashboard, carrying ``?github=connected|pending|cancelled`` so the
        UI can render the outcome.

    Raises:
        AuthError: 401 — the state token is missing, invalid or expired (CSRF failure).
        NotFoundError: 404 — the organization named by the state no longer exists.
        ExternalServiceError: 503 ``github_not_configured``, or 502 when GitHub refused.
    """

    data = verify_state_token(state or "")
    try:
        organization_id = uuid.UUID(str(data.get("organization_id")))
    except (TypeError, ValueError) as exc:
        raise AuthError("OAuth state token is invalid.", code="state_invalid") from exc

    organization = OrganizationRepo(db).get(organization_id)
    if organization is None:
        raise NotFoundError(
            "Organization not found",
            details={"resource": "Organization", "id": str(organization_id)},
        )

    target = _safe_redirect_path(data.get("redirect_to"))

    if installation_id is None:
        # "request" means the installer could not install it themselves and an owner has
        # to approve; anything else here means the user backed out. Neither is an error.
        outcome = "pending" if (setup_action or "").strip().lower() == "request" else "cancelled"
        logger.info(
            "github_callback_without_installation",
            organization_id=str(organization_id),
            setup_action=setup_action,
            outcome=outcome,
        )
        return _frontend_redirect(target, github=outcome)

    auth = GitHubAppAuth()
    if not auth.is_configured():
        raise _not_configured()

    with GitHubClient(auth.app_jwt(), base_url=settings.github_api_url) as client:
        payload = client.get_json(f"/app/installations/{int(installation_id)}")
    if not isinstance(payload, dict):
        raise ExternalServiceError(
            "GitHub returned an unexpected response for this installation.",
            service="github",
        )

    installations = InstallationRepo(db)
    installation, created = installations.upsert_from_webhook(
        payload,
        organization_id=organization_id,
    )
    if installation is None:
        # Unreachable: upsert only declines when no tenant was supplied, and one always
        # is here. Asserted rather than assumed, because the return became optional for
        # the webhook's sake and a silent None would be a 500 further down.
        raise ExternalServiceError(
            "The installation could not be recorded.",
            service="github",
            details={"installation_id": str(installation_id)},
        )

    # Claim the installation for the organisation that actually completed this flow.
    #
    # `organization_id` above is only honoured when the row is NEW, and it usually is
    # not: GitHub delivers `installation.created` to the webhook before it redirects the
    # browser here, and that handler has no signed state to read a tenant from -- so it
    # falls back to get_or_create_for_github_account and parks the installation on a
    # brand-new organisation named after the GitHub login, with no users in it.
    #
    # The result is silent and total. The person who just installed the App is sitting in
    # their real organisation, which now has no installation at all, so the connect screen
    # keeps asking them to install something they can see is installed. Observed exactly
    # once and it cost a tester their whole first session: org "Hora" created 13:49:14,
    # stub org "amitosh2002" created 13:49:25, installation attached to the stub.
    #
    # The signed state is the better authority -- it proves an authenticated member of
    # this organisation started the flow, and GitHub only hands installation_id to
    # whoever actually performed the installation.
    #
    # Only a stub is taken over, never a tenant with members. Moving an installation
    # between two real organisations is not something a redirect should be able to do.
    if installation.organization_id != organization_id:
        occupants = (
            db.execute(
                select(func.count())
                .select_from(User)
                .where(User.organization_id == installation.organization_id)
            ).scalar_one()
            or 0
        )
        if occupants == 0:
            stranded = installation.organization_id
            installations.update(installation, organization_id=organization_id)
            logger.info(
                "github_installation_reclaimed",
                installation_id=installation.installation_id,
                from_organization_id=str(stranded),
                to_organization_id=str(organization_id),
                reason="webhook_created_stub_organization",
            )
        else:
            logger.warning(
                "github_installation_owned_elsewhere",
                installation_id=installation.installation_id,
                owner_organization_id=str(installation.organization_id),
                requesting_organization_id=str(organization_id),
                occupants=occupants,
            )

    db.commit()

    # Committed first, dispatched second -- see the docstring.
    # NOT dispatched any more.
    #
    # This used to import every repository the installation could see, the moment it was
    # installed. On an account with fifty repositories that is fifty rows nobody chose,
    # and it makes connecting the App look like it helped itself to the whole account.
    #
    # The installation is recorded here; what to analyse is picked afterwards from
    # GET /github/installations/{id}/available -- one at a time, or all at once from the
    # same screen when that is genuinely what is wanted.
    #
    # sync_installation_task.delay(str(installation.installation_id))

    logger.info(
        "github_installation_connected",
        organization_id=str(organization_id),
        installation_id=installation.installation_id,
        account_login=installation.account_login,
        created=created,
        setup_action=setup_action,
    )
    return _frontend_redirect(
        target,
        github="connected",
        installation_id=str(installation.installation_id),
    )


@router.get(
    "/github/installations",
    response_model=list[InstallationRead],
    summary="List the organization's GitHub App installations",
    responses={401: {"description": "Missing, expired or invalid bearer token."}},
)
def list_installations(
    db: SessionDep,
    organization: OrgDep,
    include_deleted: Annotated[
        bool,
        Query(description="Include installations the App has been uninstalled from."),
    ] = False,
) -> list[InstallationRead]:
    """List the GitHub App installations linked to the caller's organization.

    Requires: any authenticated, active member of the organization.

    This reads CodeLens' own rows and calls no GitHub API, so it answers **200 with an
    empty list** on a deployment that has no App credentials rather than the 503 the
    install-flow endpoints return. That keeps the dashboard's "connect GitHub" screen
    renderable in the credential-free mode the product explicitly supports (build
    contract section 15) — a 503 here would show an error page where an empty state
    belongs. Note that ``docs/api.md`` describes 503 as blanket behaviour for the whole
    ``/github`` group; the contract scopes it to the install/webhook endpoints, and this
    follows the contract.

    Uninstalled installations are soft-deleted, so historical analyses stay readable;
    they are hidden unless ``include_deleted`` is set.

    Args:
        db: Request-scoped session.
        organization: The caller's tenant — the only one whose rows are visible.
        include_deleted: Include soft-deleted installations.

    Returns:
        The installations, newest first.
    """
    rows = InstallationRepo(db).list_for_organization(
        organization.id,
        include_deleted=include_deleted,
    )
    return [InstallationRead.model_validate(row) for row in rows]


@router.get(
    "/github/installations/{installation_id}/available",
    response_model=list[GitHubRepositorySummary],
    summary="List repositories the installation can see",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        404: {"description": "No such installation for the caller's organization."},
        503: {"description": "No GitHub App credentials are configured."},
    },
)
def available_repositories(
    installation_id: str,
    db: SessionDep,
    organization: OrgDep,
    user: CurrentUser,
) -> list[GitHubRepositorySummary]:
    """Show what could be imported, without importing any of it.

    Installing the App used to import every repository it could see. On an account with
    fifty that is fifty rows nobody asked for, each of which the user then has to
    understand, ignore or delete -- and CodeLens looks like it has helped itself to the
    whole account. Connecting an App and choosing what to analyse are two different
    decisions, and this endpoint is what lets the second one be made deliberately.

    Reads only. Nothing here writes a repository row; ``POST /repositories`` does that,
    one at a time, and ``POST .../sync`` does it for everything at once when that is
    genuinely what the user wants.

    ``is_connected`` marks the ones already tracked, so the list can show them as
    imported rather than offering to import them twice.

    Requires: any authenticated, active member of the organization.
    """
    installation = _resolve_installation(db, organization.id, installation_id)

    auth = GitHubAppAuth()
    with auth.installation_client(int(installation.installation_id)) as client:
        raw = client.list_installation_repositories(max_items=AVAILABLE_REPOSITORY_LIMIT)

    # One query for the ids already tracked, rather than a lookup per row.
    connected: set[int] = set(
        db.execute(
            select(Repository.github_repo_id).where(Repository.organization_id == organization.id)
        )
        .scalars()
        .all()
    )

    summaries: list[GitHubRepositorySummary] = []
    for repo in raw:
        github_id = repo.get("id")
        if github_id is None:
            continue
        owner = (repo.get("owner") or {}).get("login") or ""
        summaries.append(
            GitHubRepositorySummary(
                id=int(github_id),
                full_name=str(repo.get("full_name") or ""),
                name=str(repo.get("name") or ""),
                owner=str(owner),
                private=bool(repo.get("private", False)),
                default_branch=str(repo.get("default_branch") or "main"),
                html_url=str(repo.get("html_url") or ""),
                language=repo.get("language"),
                description=repo.get("description"),
                updated_at=repo.get("updated_at"),
                is_connected=int(github_id) in connected,
            )
        )

    summaries.sort(key=lambda item: item.full_name.lower())
    logger.info(
        "github_available_repositories_listed",
        installation_id=str(installation.id),
        seen=len(summaries),
        connected=sum(1 for item in summaries if item.is_connected),
    )
    return summaries


@router.post(
    "/github/installations/{installation_id}/sync",
    response_model=list[RepositoryRead],
    summary="Re-sync an installation's repositories from GitHub",
    responses={
        401: {"description": "Missing, expired or invalid bearer token."},
        403: {"description": "Requires the `admin` or `owner` role."},
        404: {"description": "No such installation in this organization."},
        502: {"description": "GitHub refused the request."},
        503: {"description": "No GitHub App credentials are configured."},
    },
)
def sync_installation_repos(
    installation_id: Annotated[
        str,
        Path(description="The installation's CodeLens UUID, or GitHub's numeric id."),
    ],
    db: SessionDep,
    organization: OrgDep,
    actor: AdminUser,
) -> list[RepositoryRead]:
    """Reconcile one installation's repository list with GitHub, synchronously.

    Requires: the **admin** or **owner** role. This is an organization-wide
    reconciliation that both connects new repositories and *deactivates* ones the
    installation no longer covers, so it is not a read a casual member should be able to
    trigger. (Deactivation is reversible and preserves every version, symbol and finding;
    a repository that comes back simply flips the flag.)

    Runs inline rather than returning a job, because it is a single bounded GitHub call
    plus an upsert — the dashboard's "Connect" screen wants the refreshed list in the
    same response. The identical work runs asynchronously as ``codelens.sync_installation``
    after installation webhooks, where nobody is waiting.

    Args:
        installation_id: Either identifier; resolved against the caller's tenant only.
        db: Request-scoped session.
        organization: The caller's tenant.
        actor: The authorizing admin or owner.

    Returns:
        The repositories the installation now covers, ordered by full name. Empty when
        the App has been uninstalled — an honest answer, not an error.

    Raises:
        NotFoundError: 404 — unknown installation, or one owned by another organization
            (indistinguishable by design).
        ExternalServiceError: 503 ``github_not_configured`` with no App credentials;
            502 when GitHub refused the request. Nothing is written in either case.
    """
    installation = _resolve_installation(db, organization.id, installation_id)

    repositories = sync_installation_repositories(db, installation)
    db.commit()

    logger.info(
        "github_installation_synced",
        organization_id=str(organization.id),
        installation_id=installation.installation_id,
        user_id=str(actor.id),
        repositories=len(repositories),
    )
    return [RepositoryRead.model_validate(repository) for repository in repositories]
