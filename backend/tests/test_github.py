"""GitHub App installation: the install URL, the callback, and installation management.

Two things here are worth more than the happy path.

**The signed ``state`` is the only thing holding the tenant together.** ``GET
/github/callback`` is a browser navigation initiated by GitHub, so it carries no
``Authorization`` header and there is no ``CurrentUser`` to scope the write to. The
binding rides inside the token ``GET /github/install`` minted: an HS256 JWT with a
ten-minute TTL carrying the organization id, which is simultaneously the CSRF nonce and
the capability that says *which* tenant an installation attaches to. A missing, forged,
expired, wrongly-signed or wrong-typed state must abort the exchange -- never fall back to
"best effort", because the fallback would be "write it into whichever tenant is
convenient". The state also carries the post-install redirect, so it is tested as an
open-redirect surface too.

**The whole GitHub integration is optional** (build-contract section 15). With the App
block of ``.env`` empty -- which is the suite's default, and a supported deployment mode --
the install-flow endpoints answer **503 ``github_not_configured``** with a message naming
the missing variables, and ``GET /github/installations`` answers **200 with an empty
list** so the dashboard's "connect GitHub" screen renders an empty state rather than an
error page. Neither may become a 500, and the rest of the product keeps working from a
public clone URL.

Every GitHub call runs through ``stub_github``: a real ``GitHubClient`` on an
``httpx.MockTransport``, so retries, pagination and error translation are exercised for
real and only the socket is gone.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1 import github as github_routes
from app.api.v1.github import DEFAULT_POST_INSTALL_PATH
from app.core.config import settings
from app.core.security import OAUTH_STATE_TTL_SECONDS, generate_state_token, verify_state_token
from app.models import GitHubInstallation, Organization, Repository, User
from app.schemas.github import InstallationRead, InstallUrlResponse
from app.schemas.repository import RepositoryRead
from tests import factories
from tests.conftest import StubGitHub

API = "/api/v1"

INSTALL_URL = f"{API}/github/install"
CALLBACK_URL = f"{API}/github/callback"
INSTALLATIONS_URL = f"{API}/github/installations"

#: The App slug ``GET /app`` reports in these tests.
APP_HTML_URL = "https://github.com/apps/codelens-ai-test"

#: A repository the stubbed installation covers.
LEDGER_REPO: dict[str, Any] = {
    "id": 808_080,
    "name": "ledger",
    "full_name": "acme-eng/ledger",
    "owner": {"login": "acme-eng"},
    "private": True,
    "default_branch": "main",
    "clone_url": "https://github.com/acme-eng/ledger.git",
    "html_url": "https://github.com/acme-eng/ledger",
    "language": "Python",
}


@pytest.fixture(autouse=True)
def clean_app_metadata_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give every test its own ``GET /app`` memo.

    ``_APP_HTML_URL_CACHE`` is keyed by App id and lives for the life of the process, so
    without this a test that resolved the slug would silently satisfy the next test's
    "GitHub is unreachable, fall back to OAuth" setup.
    """
    monkeypatch.setattr(github_routes, "_APP_HTML_URL_CACHE", {})


@pytest.fixture(autouse=True)
def no_token_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``GitHubAppAuth`` from waiting on a Redis that is not running.

    The installation-token cache is best-effort and already survives a cache miss; what it
    does not survive quickly is a connect timeout, which adds seconds to every sync test.
    Reporting "no cache" at the ``get_redis`` seam is the same path a Redis-less
    deployment takes.
    """
    from app.core import deps as deps_module

    monkeypatch.setattr(deps_module, "get_redis", lambda: None)


@pytest.fixture()
def configured_app(stub_github: StubGitHub) -> StubGitHub:
    """Make the GitHub App fully configured, with its metadata route registered."""
    stub_github.enable()
    stub_github.route("GET", "/app", json={"html_url": APP_HTML_URL})
    return stub_github


@pytest.fixture()
def sync_dispatches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record ``codelens.sync_installation`` dispatches instead of reaching the broker."""
    from app.workers import tasks as tasks_module

    sent: list[str] = []
    monkeypatch.setattr(
        tasks_module.sync_installation,
        "delay",
        lambda installation_id, *_, **__: sent.append(str(installation_id)),
    )
    return sent


def _state_of(url: str) -> str:
    """Pull the ``state`` query parameter out of an install URL."""
    query = parse_qs(urlsplit(url).query)
    assert "state" in query, f"no state parameter in {url}"
    return query["state"][0]


def _installation_payload(installation_id: int = 42_424_242) -> dict[str, Any]:
    """The object ``GET /app/installations/{id}`` returns."""
    return {
        "id": installation_id,
        "account": {"login": "acme-eng", "id": 5150, "type": "Organization"},
        "target_type": "Organization",
        "permissions": {"contents": "read", "pull_requests": "write"},
        "events": ["pull_request", "push"],
        "repository_selection": "all",
    }


# ============================================================= install url ==


def test_the_install_url_carries_a_signed_state_bound_to_the_caller(
    authed_client: TestClient,
    configured_app: StubGitHub,
    org: Organization,
    user: User,
) -> None:
    """The state is the tenant binding the unauthenticated callback will rely on."""
    response = authed_client.get(INSTALL_URL)

    assert response.status_code == 200
    url = InstallUrlResponse.model_validate(response.json()).url
    assert url.startswith(f"{APP_HTML_URL}/installations/new")

    data = verify_state_token(_state_of(url))
    assert data["organization_id"] == str(org.id)
    assert data["user_id"] == str(user.id)
    assert data["redirect_to"] == DEFAULT_POST_INSTALL_PATH


def test_the_state_is_short_lived(
    authed_client: TestClient,
    configured_app: StubGitHub,
) -> None:
    """A URL handed out here is not a durable capability -- it expires in ten minutes."""
    url = authed_client.get(INSTALL_URL).json()["url"]

    claims = jwt.decode(
        _state_of(url),
        settings.secret_key,
        algorithms=[settings.algorithm],
        issuer="codelens",
    )

    assert claims["type"] == "oauth_state"
    assert 0 < claims["exp"] - claims["iat"] <= OAUTH_STATE_TTL_SECONDS


def test_the_install_url_round_trips_a_same_origin_redirect(
    authed_client: TestClient,
    configured_app: StubGitHub,
) -> None:
    """A dashboard path survives the trip through GitHub inside the signed state."""
    url = authed_client.get(INSTALL_URL, params={"redirect_to": "/settings/github"}).json()["url"]

    assert verify_state_token(_state_of(url))["redirect_to"] == "/settings/github"


@pytest.mark.parametrize(
    "hostile",
    ["https://evil.example.com/steal", "//evil.example.com", "/\\evil.example.com", "no-slash"],
    ids=["absolute", "scheme-relative", "backslash", "relative"],
)
def test_the_install_url_refuses_to_become_an_open_redirector(
    hostile: str,
    authed_client: TestClient,
    configured_app: StubGitHub,
) -> None:
    """An absolute target would be a phishing hop wearing GitHub's branding."""
    url = authed_client.get(INSTALL_URL, params={"redirect_to": hostile}).json()["url"]

    assert verify_state_token(_state_of(url))["redirect_to"] == DEFAULT_POST_INSTALL_PATH


def test_the_install_url_falls_back_to_the_oauth_authorize_endpoint(
    authed_client: TestClient,
    stub_github: StubGitHub,
) -> None:
    """When ``GET /app`` cannot be reached, the OAuth entry point still works.

    The slug lives nowhere in configuration -- there is no ``GITHUB_APP_SLUG`` -- so the
    canonical installation page depends on a GitHub round trip. Losing it must degrade to
    the authorize URL, which needs only the client id, rather than fail the request.
    """
    stub_github.enable()  # deliberately no ``GET /app`` route registered

    response = authed_client.get(INSTALL_URL)

    assert response.status_code == 200
    url = InstallUrlResponse.model_validate(response.json()).url
    assert url.startswith("https://github.com/login/oauth/authorize?")
    query = parse_qs(urlsplit(url).query)
    assert query["client_id"] == [settings.github_client_id]
    assert verify_state_token(query["state"][0])["redirect_to"] == DEFAULT_POST_INSTALL_PATH


def test_the_install_url_is_503_without_any_credentials(
    authed_client: TestClient,
    stub_github: StubGitHub,
) -> None:
    """Build-contract section 15: an honest 503 naming the variables, not a 500."""
    response = authed_client.get(INSTALL_URL)

    assert response.status_code == 503
    error = response.json()["error"]
    assert error["code"] == "github_not_configured"
    assert "GITHUB_APP_ID" in error["message"]
    assert "public clone URL" in error["message"]


def test_the_install_url_requires_authentication(
    client: TestClient,
    configured_app: StubGitHub,
) -> None:
    """The state must be minted for a known caller, so there is no anonymous path."""
    response = client.get(INSTALL_URL)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_missing"


# ================================================================ callback ==


def test_the_callback_records_the_installation_and_returns_to_the_dashboard(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
    db_session: Session,
) -> None:
    """The happy path: verify the state, fetch the truth from GitHub, commit, then sync."""
    configured_app.route("GET", "/app/installations/42424242", json=_installation_payload())
    state = generate_state_token(
        {"organization_id": str(org.id), "user_id": None, "redirect_to": "/settings/github"}
    )

    response = client.get(
        CALLBACK_URL,
        params={"state": state, "installation_id": 42_424_242, "setup_action": "install"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{settings.frontend_url}/settings/github?")
    query = parse_qs(urlsplit(location).query)
    assert query["github"] == ["connected"]
    assert query["installation_id"] == ["42424242"]

    stored = db_session.execute(
        select(GitHubInstallation).where(GitHubInstallation.installation_id == 42_424_242)
    ).scalar_one()
    assert stored.organization_id == org.id
    assert stored.account_login == "acme-eng"
    assert sync_dispatches == ["42424242"], "the sync is dispatched only after the commit"


def test_the_callback_takes_the_tenant_from_the_state_not_the_query_string(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    other_org: Organization,
    org: Organization,
    db_session: Session,
) -> None:
    """The installation lands in the organization the *token* names, and nowhere else."""
    configured_app.route("GET", "/app/installations/42424242", json=_installation_payload())
    state = generate_state_token({"organization_id": str(other_org.id)})

    response = client.get(
        CALLBACK_URL,
        params={"state": state, "installation_id": 42_424_242, "organization_id": str(org.id)},
        follow_redirects=False,
    )

    assert response.status_code == 302
    stored = db_session.execute(
        select(GitHubInstallation).where(GitHubInstallation.installation_id == 42_424_242)
    ).scalar_one()
    assert stored.organization_id == other_org.id


def test_the_callback_without_a_state_is_401(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    db_session: Session,
) -> None:
    """No state is a CSRF failure, not an anonymous install."""
    response = client.get(
        CALLBACK_URL,
        params={"installation_id": 42_424_242},
        follow_redirects=False,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "state_missing"
    assert db_session.execute(select(GitHubInstallation)).scalars().all() == []
    assert sync_dispatches == []


def test_the_callback_with_a_tampered_state_is_401(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
    db_session: Session,
) -> None:
    """Flipping a character in the payload invalidates the signature, and nothing is written."""
    state = generate_state_token({"organization_id": str(org.id)})
    header, payload, signature = state.split(".")
    tampered = f"{header}.{payload[:-4]}AAAA.{signature}"

    response = client.get(
        CALLBACK_URL,
        params={"state": tampered, "installation_id": 42_424_242},
        follow_redirects=False,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "state_invalid"
    assert db_session.execute(select(GitHubInstallation)).scalars().all() == []
    assert sync_dispatches == []


def test_the_callback_with_a_state_signed_by_another_key_is_401(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
) -> None:
    """A forged token minted with a different secret is rejected by the signature check."""
    forged = jwt.encode(
        {
            "type": "oauth_state",
            "iss": "codelens",
            "exp": 9_999_999_999,
            "data": {"organization_id": str(org.id)},
        },
        "an-entirely-different-signing-key",
        algorithm=settings.algorithm,
    )

    response = client.get(
        CALLBACK_URL,
        params={"state": forged, "installation_id": 42_424_242},
        follow_redirects=False,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "state_invalid"
    assert sync_dispatches == []


def test_the_callback_with_an_expired_state_is_401(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
) -> None:
    """Ten minutes is the whole point of the TTL; a stale URL is not a standing permit."""
    stale = generate_state_token({"organization_id": str(org.id)}, ttl_seconds=-30)

    response = client.get(
        CALLBACK_URL,
        params={"state": stale, "installation_id": 42_424_242},
        follow_redirects=False,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "state_expired"


def test_the_callback_rejects_a_token_of_the_wrong_type(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    auth_headers: dict[str, str],
    org: Organization,
) -> None:
    """An access token is not a state token, however validly it is signed."""
    access_token = auth_headers["Authorization"].removeprefix("Bearer ")

    response = client.get(
        CALLBACK_URL,
        params={"state": access_token, "installation_id": 42_424_242},
        follow_redirects=False,
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "state_invalid"


def test_the_callback_never_echoes_the_oauth_code(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
) -> None:
    """CodeLens stores no long-lived GitHub credential, so the code is dropped (ADR-0012).

    The redirect target lands in the browser's history and in every intermediate access
    log, so the code must not survive into it.
    """
    configured_app.route("GET", "/app/installations/42424242", json=_installation_payload())
    state = generate_state_token({"organization_id": str(org.id)})

    response = client.get(
        CALLBACK_URL,
        params={
            "state": state,
            "installation_id": 42_424_242,
            "code": "oauth-code-that-must-not-leak",
        },
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert "oauth-code-that-must-not-leak" not in response.headers["location"]
    assert "code=" not in response.headers["location"]
    assert state not in response.headers["location"]


def test_the_callback_redirect_cannot_be_pointed_off_site(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
) -> None:
    """Even a *signed* hostile ``redirect_to`` is normalised before the 302 is built."""
    configured_app.route("GET", "/app/installations/42424242", json=_installation_payload())
    state = generate_state_token(
        {"organization_id": str(org.id), "redirect_to": "https://evil.example.com/harvest"}
    )

    response = client.get(
        CALLBACK_URL,
        params={"state": state, "installation_id": 42_424_242},
        follow_redirects=False,
    )

    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(f"{settings.frontend_url}{DEFAULT_POST_INSTALL_PATH}")
    assert "evil.example.com" not in location


def test_the_callback_reports_a_cancelled_install(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
) -> None:
    """Backing out of the GitHub screen is a normal outcome, not an error."""
    state = generate_state_token({"organization_id": str(org.id)})

    response = client.get(CALLBACK_URL, params={"state": state}, follow_redirects=False)

    assert response.status_code == 302
    assert parse_qs(urlsplit(response.headers["location"]).query)["github"] == ["cancelled"]
    assert sync_dispatches == []


def test_the_callback_reports_an_install_awaiting_approval(
    client: TestClient,
    configured_app: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
) -> None:
    """``setup_action=request`` means an owner still has to approve it."""
    state = generate_state_token({"organization_id": str(org.id)})

    response = client.get(
        CALLBACK_URL,
        params={"state": state, "setup_action": "request"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert parse_qs(urlsplit(response.headers["location"]).query)["github"] == ["pending"]


def test_the_callback_is_503_without_credentials(
    client: TestClient,
    stub_github: StubGitHub,
    sync_dispatches: list[str],
    org: Organization,
    db_session: Session,
) -> None:
    """A valid state cannot conjure an App key; the honest answer is 503, not a 500."""
    state = generate_state_token({"organization_id": str(org.id)})

    response = client.get(
        CALLBACK_URL,
        params={"state": state, "installation_id": 42_424_242},
        follow_redirects=False,
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "github_not_configured"
    assert db_session.execute(select(GitHubInstallation)).scalars().all() == []


# =========================================================== installations ==


def test_installations_are_listed_for_the_callers_organization(
    authed_client: TestClient,
    github_installation: GitHubInstallation,
    org: Organization,
) -> None:
    """This reads CodeLens' own rows and calls no GitHub API."""
    response = authed_client.get(INSTALLATIONS_URL)

    assert response.status_code == 200
    rows = [InstallationRead.model_validate(item) for item in response.json()]
    assert [row.id for row in rows] == [github_installation.id]
    assert rows[0].organization_id == org.id
    assert rows[0].installation_id == github_installation.installation_id


def test_another_organizations_installation_is_invisible(
    other_org_client: TestClient,
    github_installation: GitHubInstallation,
) -> None:
    """Tenancy on a list endpoint is an empty list, not somebody else's row."""
    response = other_org_client.get(INSTALLATIONS_URL)

    assert response.status_code == 200
    assert response.json() == []


def test_uninstalled_installations_are_hidden_unless_asked_for(
    authed_client: TestClient,
    github_installation: GitHubInstallation,
    db_session: Session,
) -> None:
    """Uninstalling soft-deletes, so historical analyses stay readable."""
    from datetime import UTC, datetime

    github_installation.deleted_at = datetime.now(UTC)
    db_session.flush()

    hidden = authed_client.get(INSTALLATIONS_URL)
    shown = authed_client.get(INSTALLATIONS_URL, params={"include_deleted": True})

    assert hidden.json() == []
    assert [item["id"] for item in shown.json()] == [str(github_installation.id)]


def test_listing_installations_degrades_to_an_empty_list_without_credentials(
    authed_client: TestClient,
    stub_github: StubGitHub,
) -> None:
    """Section 15: the "connect GitHub" screen must render an empty state, not an error.

    Note that ``docs/api.md`` describes 503 as blanket behaviour for the whole ``/github``
    group; the contract scopes it to the install/webhook endpoints, and the route follows
    the contract. A 503 here would put an error page where an empty state belongs.
    """
    assert not settings.github_app_id

    response = authed_client.get(INSTALLATIONS_URL)

    assert response.status_code == 200
    assert response.json() == []


def test_listing_installations_requires_authentication(client: TestClient) -> None:
    """There is no anonymous view of a tenant's installations."""
    response = client.get(INSTALLATIONS_URL)

    assert response.status_code == 401


# =================================================================== sync ==


def test_sync_returns_the_repositories_the_installation_covers(
    admin_client: TestClient,
    configured_app: StubGitHub,
    github_installation: GitHubInstallation,
    org: Organization,
    db_session: Session,
) -> None:
    """The dashboard's Connect screen wants the refreshed list in the same response."""
    configured_app.route(
        "GET",
        "/installation/repositories",
        json={"total_count": 1, "repositories": [LEDGER_REPO]},
    )

    response = admin_client.post(f"{INSTALLATIONS_URL}/{github_installation.installation_id}/sync")

    assert response.status_code == 200
    rows = [RepositoryRead.model_validate(item) for item in response.json()]
    assert [row.full_name for row in rows] == ["acme-eng/ledger"]
    assert rows[0].is_active is True

    stored = db_session.execute(
        select(Repository).where(Repository.github_repo_id == LEDGER_REPO["id"])
    ).scalar_one()
    assert stored.organization_id == org.id
    assert stored.installation_id == github_installation.id


def test_sync_accepts_either_identifier(
    admin_client: TestClient,
    configured_app: StubGitHub,
    github_installation: GitHubInstallation,
) -> None:
    """Both the CodeLens UUID and GitHub's numeric id are natural to hold, so both work."""
    configured_app.route(
        "GET",
        "/installation/repositories",
        json={"total_count": 1, "repositories": [LEDGER_REPO]},
    )

    by_uuid = admin_client.post(f"{INSTALLATIONS_URL}/{github_installation.id}/sync")
    by_number = admin_client.post(f"{INSTALLATIONS_URL}/{github_installation.installation_id}/sync")

    assert by_uuid.status_code == 200
    assert by_number.status_code == 200
    assert by_uuid.json()[0]["id"] == by_number.json()[0]["id"]


def test_sync_deactivates_a_repository_the_installation_no_longer_covers(
    admin_client: TestClient,
    configured_app: StubGitHub,
    github_installation: GitHubInstallation,
    org: Organization,
    db_session: Session,
) -> None:
    """Deactivation is reversible and preserves every version, symbol and finding."""
    dropped = factories.make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/retired",
        github_repo_id=717_171,
    )
    dropped.installation_id = github_installation.id
    db_session.flush()
    configured_app.route(
        "GET",
        "/installation/repositories",
        json={"total_count": 1, "repositories": [LEDGER_REPO]},
    )

    response = admin_client.post(f"{INSTALLATIONS_URL}/{github_installation.installation_id}/sync")

    assert response.status_code == 200
    assert "acme-eng/retired" not in {item["full_name"] for item in response.json()}
    db_session.refresh(dropped)
    assert dropped.is_active is False
    assert db_session.get(Repository, dropped.id) is not None, "the row is kept, not deleted"


def test_sync_of_an_empty_installation_is_an_empty_list(
    admin_client: TestClient,
    configured_app: StubGitHub,
    github_installation: GitHubInstallation,
) -> None:
    """An App that has been uninstalled covers nothing -- an honest answer, not an error."""
    configured_app.route(
        "GET",
        "/installation/repositories",
        json={"total_count": 0, "repositories": []},
    )

    response = admin_client.post(f"{INSTALLATIONS_URL}/{github_installation.installation_id}/sync")

    assert response.status_code == 200
    assert response.json() == []


def test_sync_requires_the_admin_role(
    authed_client: TestClient,
    configured_app: StubGitHub,
    github_installation: GitHubInstallation,
) -> None:
    """A member cannot trigger an organization-wide reconciliation that deactivates rows."""
    configured_app.route(
        "GET",
        "/installation/repositories",
        json={"total_count": 1, "repositories": [LEDGER_REPO]},
    )

    response = authed_client.post(f"{INSTALLATIONS_URL}/{github_installation.installation_id}/sync")

    assert response.status_code == 403
    assert configured_app.requests_for("GET", "/installation/repositories") == []


def test_sync_of_another_organizations_installation_is_404(
    other_org_client: TestClient,
    configured_app: StubGitHub,
    github_installation: GitHubInstallation,
) -> None:
    """404-not-403, so the endpoint cannot be walked to discover which ids exist.

    ``other_org_user`` is an *owner* inside their own organization, so a 404 here proves
    the tenant filter fired rather than a role check that happened to run first.
    """
    response = other_org_client.post(
        f"{INSTALLATIONS_URL}/{github_installation.installation_id}/sync"
    )

    assert response.status_code == 404
    assert response.json()["error"]["details"]["resource"] == "GitHubInstallation"
    assert configured_app.requests_for("GET", "/installation/repositories") == []


def test_sync_of_an_unknown_installation_is_404(
    admin_client: TestClient,
    configured_app: StubGitHub,
) -> None:
    """An id that names nothing answers exactly like one that belongs to someone else."""
    response = admin_client.post(f"{INSTALLATIONS_URL}/99999999/sync")

    assert response.status_code == 404
    assert response.json()["error"]["details"]["resource"] == "GitHubInstallation"


def test_sync_is_503_without_credentials(
    admin_client: TestClient,
    stub_github: StubGitHub,
    github_installation: GitHubInstallation,
    db_session: Session,
) -> None:
    """Nothing is written when the App key is missing; the failure is named, not generic."""
    response = admin_client.post(f"{INSTALLATIONS_URL}/{github_installation.installation_id}/sync")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "github_not_configured"
    assert db_session.execute(select(Repository)).scalars().all() == []


def test_sync_translates_a_github_refusal_into_502(
    admin_client: TestClient,
    configured_app: StubGitHub,
    github_installation: GitHubInstallation,
    db_session: Session,
) -> None:
    """GitHub saying no is an upstream failure, reported as such and never as a 500."""
    configured_app.route(
        "GET",
        "/installation/repositories",
        status_code=403,
        json={"message": "Resource not accessible by integration"},
    )

    response = admin_client.post(f"{INSTALLATIONS_URL}/{github_installation.installation_id}/sync")

    assert response.status_code == 502
    assert response.json()["error"]["details"]["service"] == "github"
    assert db_session.execute(select(Repository)).scalars().all() == []
