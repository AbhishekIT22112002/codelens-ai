"""The repository CRUD surface and the two dashboard scorecards.

Seven endpoints, and three properties that are worth more than the happy paths:

**Tenancy is the whole security model.** Every path carrying a ``{repository_id}``
resolves through :func:`app.api.deps.get_repository_for_user`, which reports another
organization's repository as **404, never 403** (ADR-0014). A 403 would confirm the id
exists, turning the endpoints into an oracle for walking other tenants' repository ids.
:func:`test_a_foreign_repository_is_indistinguishable_from_an_absent_one` asserts the
stronger form of that: the body for a foreign id is byte-identical to the body for an id
that never existed, apart from the id the caller themselves sent.

**Pagination arithmetic is a contract, not a detail.** ``pages`` and ``total`` drive the
frontend's pager, ``page_size`` is capped server-side at 100, and a page beyond the end
must be an empty page rather than an error.

**Connecting works without GitHub credentials** (build-contract section 15). The suite
runs with the App unconfigured -- which is the deployment mode a self-hoster starts in --
so ``POST /repositories`` must still connect a repository, under the stable *negative*
synthetic id that keeps ``UniqueConstraint(organization_id, github_repo_id)`` meaningful.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.repositories import (
    DEFAULT_HOTSPOT_LIMIT,
    HEALTH_WEIGHTS,
    HOTSPOT_ALERT_SCORE,
    MAX_HOTSPOT_LIMIT,
)
from app.models import Organization, Repository, RepositoryVersion, User
from app.models.enums import AnalysisStatus, Language, RiskLevel
from app.schemas.repository import (
    HotspotRead,
    RepositoryDetail,
    RepositoryHealth,
    RepositoryRead,
)
from tests.factories import (
    make_file,
    make_file_metrics,
    make_pr_analysis,
    make_repository,
    make_risk_profile,
    make_symbol,
    make_symbol_metrics,
)

REPOSITORIES_URL = "/api/v1/repositories"

#: Every route in this module that carries a ``{repository_id}``, as
#: ``(method, path suffix, json body)``. Used to prove tenancy on all of them at once.
SCOPED_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "", None),
    ("PATCH", "", {"analysis_enabled": False}),
    ("DELETE", "", None),
    ("GET", "/health", None),
    ("GET", "/hotspots", None),
]


def _url(repository_id: uuid.UUID | str, suffix: str = "") -> str:
    """Build the absolute URL of one repository-scoped route."""
    return f"{REPOSITORIES_URL}/{repository_id}{suffix}"


def _full_names(body: dict[str, Any]) -> list[str]:
    """Pull the ``full_name`` of every item out of a ``Page[RepositoryRead]`` body."""
    return [item["full_name"] for item in body["items"]]


# ================================================================ GET /repositories ==


def test_list_returns_only_the_callers_repositories(
    authed_client: TestClient,
    repository: Repository,
    other_repository: Repository,
) -> None:
    """A tenant's listing never contains another tenant's repository."""
    response = authed_client.get(REPOSITORIES_URL)

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert _full_names(body) == ["acme-eng/payments"]

    listed = RepositoryRead.model_validate(body["items"][0])
    assert listed.id == repository.id
    assert listed.organization_id == repository.organization_id
    assert str(other_repository.id) not in response.text


def test_list_requires_authentication(client: TestClient) -> None:
    """An anonymous caller gets 401 with a bearer challenge, not an empty page."""
    response = client.get(REPOSITORIES_URL)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "token_missing"
    assert response.headers["www-authenticate"].startswith("Bearer")


def test_list_is_ordered_by_full_name(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
    repository: Repository,
) -> None:
    """Ordering is by ``full_name``, so the page is stable between requests."""
    for full_name in ("acme-eng/zeta", "acme-eng/alpha", "acme-eng/mid"):
        make_repository(db_session, organization=org, full_name=full_name)

    response = authed_client.get(REPOSITORIES_URL, params={"page_size": 100})

    assert response.status_code == 200
    assert _full_names(response.json()) == [
        "acme-eng/alpha",
        "acme-eng/mid",
        "acme-eng/payments",
        "acme-eng/zeta",
    ]


def test_list_pagination_splits_the_rows_and_reports_the_maths(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
    repository: Repository,
) -> None:
    """Five rows at ``page_size=2`` are three pages: 2 + 2 + 1, with no overlap."""
    for index in range(4):
        make_repository(db_session, organization=org, full_name=f"acme-eng/extra-{index}")

    first = authed_client.get(REPOSITORIES_URL, params={"page": 1, "page_size": 2})
    second = authed_client.get(REPOSITORIES_URL, params={"page": 2, "page_size": 2})
    third = authed_client.get(REPOSITORIES_URL, params={"page": 3, "page_size": 2})

    assert (first.status_code, second.status_code, third.status_code) == (200, 200, 200)
    for page_number, response in ((1, first), (2, second), (3, third)):
        body = response.json()
        assert body["total"] == 5
        assert body["pages"] == 3
        assert body["page"] == page_number
        assert body["page_size"] == 2

    assert len(first.json()["items"]) == 2
    assert len(second.json()["items"]) == 2
    assert len(third.json()["items"]) == 1

    seen = _full_names(first.json()) + _full_names(second.json()) + _full_names(third.json())
    assert len(set(seen)) == 5
    assert seen == sorted(seen)


def test_list_page_past_the_end_is_an_empty_page_not_an_error(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """Asking for page 9 of a one-page listing is a valid, empty answer."""
    response = authed_client.get(REPOSITORIES_URL, params={"page": 9, "page_size": 20})

    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["total"] == 1
    assert body["pages"] == 1
    assert body["page"] == 9


def test_list_with_no_rows_reports_zero_pages(
    authed_client: TestClient,
    org: Organization,
) -> None:
    """``pages`` is 0 -- not 1 -- when nothing matches, per the ``Page`` contract."""
    response = authed_client.get(REPOSITORIES_URL)

    assert response.status_code == 200
    body = response.json()
    assert body == {"items": [], "total": 0, "page": 1, "page_size": 20, "pages": 0}


def test_list_accepts_the_maximum_page_size(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """100 is the documented ceiling and must be accepted."""
    response = authed_client.get(REPOSITORIES_URL, params={"page_size": 100})

    assert response.status_code == 200
    assert response.json()["page_size"] == 100


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"page_size": 101}, "page_size"),
        ({"page_size": 0}, "page_size"),
        ({"page": 0}, "page"),
        ({"page": -1}, "page"),
    ],
)
def test_list_rejects_out_of_range_pagination(
    authed_client: TestClient,
    params: dict[str, int],
    field: str,
) -> None:
    """Out-of-range pagination is a 422 naming the offending parameter.

    ``page_size`` is capped server-side: a client cannot ask for 101 rows and cannot
    ask for zero, and pages are 1-based.
    """
    response = authed_client.get(REPOSITORIES_URL, params=params)

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    locations = [detail["loc"] for detail in error["details"]]
    assert any(field in location for location in locations), locations


def test_list_hides_disconnected_repositories_unless_asked(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
    repository: Repository,
) -> None:
    """``is_active = false`` is hidden by default and revealed by ``include_inactive``."""
    make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/retired",
        is_active=False,
    )

    default = authed_client.get(REPOSITORIES_URL)
    including = authed_client.get(REPOSITORIES_URL, params={"include_inactive": True})

    assert _full_names(default.json()) == ["acme-eng/payments"]
    assert _full_names(including.json()) == ["acme-eng/payments", "acme-eng/retired"]
    assert including.json()["total"] == 2


def test_list_filters_by_search_term_and_analysis_switch(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
    repository: Repository,
) -> None:
    """``?q=`` matches the name case-insensitively; ``?analysis_enabled=`` is exact."""
    make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/ledger",
        analysis_enabled=False,
    )

    searched = authed_client.get(REPOSITORIES_URL, params={"q": "LEDG"})
    enabled = authed_client.get(REPOSITORIES_URL, params={"analysis_enabled": True})
    disabled = authed_client.get(REPOSITORIES_URL, params={"analysis_enabled": False})

    assert _full_names(searched.json()) == ["acme-eng/ledger"]
    assert _full_names(enabled.json()) == ["acme-eng/payments"]
    assert _full_names(disabled.json()) == ["acme-eng/ledger"]


# =============================================================== POST /repositories ==


def test_connect_by_full_name_creates_the_repository(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
) -> None:
    """A 201 carrying a ``RepositoryRead``, and a matching row in the caller's tenant."""
    response = authed_client.post(
        REPOSITORIES_URL,
        json={"full_name": "acme-eng/billing"},
    )

    assert response.status_code == 201
    created = RepositoryRead.model_validate(response.json())
    assert created.full_name == "acme-eng/billing"
    assert created.owner == "acme-eng"
    assert created.name == "billing"
    assert created.organization_id == org.id
    assert created.is_active is True
    assert created.analysis_enabled is True
    assert created.clone_url == "https://github.com/acme-eng/billing.git"

    stored = db_session.get(Repository, created.id)
    assert stored is not None
    assert stored.organization_id == org.id
    assert stored.full_name == "acme-eng/billing"


def test_connect_without_github_credentials_mints_a_negative_synthetic_id(
    authed_client: TestClient,
) -> None:
    """Section 15: no App credentials still connects, under an id GitHub can never issue.

    GitHub's repository ids are always positive, so a negative id is unambiguously
    "we synthesised this", and hashing the name (rather than defaulting to 0) keeps the
    ``(organization_id, github_repo_id)`` unique constraint meaningful for a second
    credential-less repository.
    """
    first = authed_client.post(REPOSITORIES_URL, json={"full_name": "acme-eng/one"})
    second = authed_client.post(REPOSITORIES_URL, json={"full_name": "acme-eng/two"})

    assert (first.status_code, second.status_code) == (201, 201)
    first_id = first.json()["github_repo_id"]
    second_id = second.json()["github_repo_id"]
    assert first_id < 0
    assert second_id < 0
    assert first_id != second_id


def test_connect_by_clone_url_needs_no_github_at_all(
    authed_client: TestClient,
) -> None:
    """The URL path derives owner, name and html_url without a single API call."""
    response = authed_client.post(
        REPOSITORIES_URL,
        json={"clone_url": "https://gitlab.example.com/acme/tools.git"},
    )

    assert response.status_code == 201
    created = RepositoryRead.model_validate(response.json())
    assert created.full_name == "acme/tools"
    assert created.owner == "acme"
    assert created.name == "tools"
    assert created.clone_url == "https://gitlab.example.com/acme/tools.git"
    assert created.html_url == "https://gitlab.example.com/acme/tools"


def test_connect_attaches_the_organizations_installation(
    authed_client: TestClient,
    db_session: Session,
    github_installation: Any,
) -> None:
    """An installation whose account matches the owner is selected automatically."""
    response = authed_client.post(REPOSITORIES_URL, json={"full_name": "acme-eng/gateway"})

    assert response.status_code == 201
    created = RepositoryRead.model_validate(response.json())
    assert created.installation_id == github_installation.id


def test_connect_rejects_an_unknown_installation_id(authed_client: TestClient) -> None:
    """An installation id this tenant does not own is 404 -- the same as absent."""
    response = authed_client.post(
        REPOSITORIES_URL,
        json={"full_name": "acme-eng/gateway", "installation_id": str(uuid.uuid4())},
    )

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "GitHubInstallation"


def test_connect_twice_is_a_conflict_naming_the_existing_repository(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """A duplicate connect is 409, not a silent no-op, and points at the existing row."""
    response = authed_client.post(
        REPOSITORIES_URL,
        json={"full_name": repository.full_name},
    )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "repository_already_connected"
    assert error["details"]["repository_id"] == str(repository.id)
    assert error["details"]["full_name"] == repository.full_name


def test_reconnecting_a_disconnected_repository_reactivates_it_in_place(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
) -> None:
    """Reconnecting keeps the row (and therefore its indexed history) and flips it back."""
    retired = make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/retired",
        is_active=False,
    )
    retired_id = retired.id

    response = authed_client.post(REPOSITORIES_URL, json={"full_name": "acme-eng/retired"})

    assert response.status_code == 201
    body = response.json()
    assert body["id"] == str(retired_id)
    assert body["is_active"] is True


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"full_name": "not-a-full-name"}, id="missing-slash"),
        pytest.param({"full_name": "acme-eng/"}, id="empty-name"),
        pytest.param({"full_name": "/payments"}, id="empty-owner"),
        pytest.param({}, id="neither-source"),
        pytest.param(
            {"full_name": "acme-eng/x", "clone_url": "https://example.com/a/b.git"},
            id="both-sources",
        ),
        pytest.param({"clone_url": "file:///etc/passwd"}, id="unsupported-scheme"),
    ],
)
def test_connect_rejects_malformed_bodies(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
    payload: dict[str, Any],
) -> None:
    """Malformed connect requests are 422 and write nothing."""
    response = authed_client.post(REPOSITORIES_URL, json=payload)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    statement = select(Repository).where(Repository.organization_id == org.id)
    assert db_session.execute(statement).scalars().all() == []


def test_connect_requires_authentication(client: TestClient) -> None:
    """Connecting a repository is not something an anonymous caller may do."""
    response = client.post(REPOSITORIES_URL, json={"full_name": "acme-eng/billing"})

    assert response.status_code == 401


# ========================================================= GET /repositories/{id} ==


def test_get_repository_returns_the_dashboard_summary(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
    source_file: Any,
    symbols: list[Any],
    pull_request: Any,
    pr_analysis: Any,
) -> None:
    """Detail carries the latest indexed snapshot, its counts and the last analysis."""
    response = authed_client.get(_url(repository.id))

    assert response.status_code == 200
    detail = RepositoryDetail.model_validate(response.json())
    assert detail.id == repository.id
    assert detail.latest_version is not None
    assert detail.latest_version.id == repository_version.id
    assert detail.latest_version.commit_sha == repository_version.commit_sha

    # Two files (`source_file` plus the caller file created by the `symbols` fixture),
    # three symbols and one resolved edge -- counted from the rows, not the denormalised
    # columns on the version.
    assert detail.stats.files == 2
    assert detail.stats.symbols == 3
    assert detail.stats.relationships == 1
    assert detail.stats.languages == {"python": 2}

    assert detail.open_pr_count == 1
    assert detail.last_analysis is not None
    assert detail.last_analysis.id == pr_analysis.id
    assert detail.last_analysis.pull_request_id == pull_request.id


def test_get_repository_without_an_index_returns_zeroes_not_an_error(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """A freshly connected repository is renderable: null version, zeroed counts."""
    response = authed_client.get(_url(repository.id))

    assert response.status_code == 200
    detail = RepositoryDetail.model_validate(response.json())
    assert detail.latest_version is None
    assert detail.last_analysis is None
    assert detail.open_pr_count == 0
    assert detail.stats.files == 0
    assert detail.stats.symbols == 0
    assert detail.stats.relationships == 0
    assert detail.stats.languages == {}


def test_get_repository_ignores_an_unfinished_index(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """Only an ``INDEXED`` version may be the current snapshot."""
    from app.models.enums import RepositoryVersionStatus
    from tests.factories import make_repository_version

    make_repository_version(
        db_session,
        repository=repository,
        status=RepositoryVersionStatus.INDEXING,
    )

    response = authed_client.get(_url(repository.id))

    assert response.status_code == 200
    assert response.json()["latest_version"] is None


# ======================================================= PATCH /repositories/{id} ==


def test_patch_toggles_analysis_and_persists_it(
    admin_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """The analysis switch is the point of the endpoint; it must actually be stored."""
    response = admin_client.patch(_url(repository.id), json={"analysis_enabled": False})

    assert response.status_code == 200
    assert response.json()["analysis_enabled"] is False

    db_session.refresh(repository)
    assert repository.analysis_enabled is False


def test_patch_leaves_omitted_keys_untouched(
    admin_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """True PATCH semantics: an absent key is not the same as ``null``."""
    repository.settings = {"reviewers": ["ada"]}
    db_session.flush()

    response = admin_client.patch(_url(repository.id), json={"analysis_enabled": False})

    assert response.status_code == 200
    assert response.json()["settings"] == {"reviewers": ["ada"]}
    db_session.refresh(repository)
    assert repository.settings == {"reviewers": ["ada"]}


def test_patch_replaces_settings_rather_than_merging_them(
    admin_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """Replacement is what makes "remove this key" expressible at all."""
    repository.settings = {"reviewers": ["ada"], "stale": True}
    db_session.flush()

    response = admin_client.patch(
        _url(repository.id),
        json={"settings": {"reviewers": ["grace"]}},
    )

    assert response.status_code == 200
    assert response.json()["settings"] == {"reviewers": ["grace"]}
    db_session.refresh(repository)
    assert repository.settings == {"reviewers": ["grace"]}


def test_patch_with_null_settings_resets_the_blob(
    admin_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """An explicit ``null`` clears the column to ``{}``."""
    repository.settings = {"reviewers": ["ada"]}
    db_session.flush()

    response = admin_client.patch(_url(repository.id), json={"settings": None})

    assert response.status_code == 200
    assert response.json()["settings"] == {}
    db_session.refresh(repository)
    assert repository.settings == {}


def test_patch_accepts_a_risk_profile_the_tenant_may_use(
    admin_client: TestClient,
    db_session: Session,
    org: Organization,
    repository: Repository,
) -> None:
    """A profile owned by the caller's organization is assignable."""
    profile = make_risk_profile(db_session, organization=org, name="Strict")

    response = admin_client.patch(
        _url(repository.id),
        json={"risk_profile_id": str(profile.id)},
    )

    assert response.status_code == 200
    assert response.json()["risk_profile_id"] == str(profile.id)


def test_patch_rejects_another_organizations_risk_profile(
    admin_client: TestClient,
    db_session: Session,
    other_org: Organization,
    repository: Repository,
) -> None:
    """A foreign profile id is a 404, for the same reason a foreign repository id is."""
    foreign = make_risk_profile(db_session, organization=other_org, name="Globex Strict")

    response = admin_client.patch(
        _url(repository.id),
        json={"risk_profile_id": str(foreign.id)},
    )

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["details"]["resource"] == "RiskProfile"

    db_session.refresh(repository)
    assert repository.risk_profile_id is None


def test_patch_requires_admin(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """A plain member may read the repository but may not change its analysis budget."""
    response = authed_client.patch(_url(repository.id), json={"analysis_enabled": False})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"

    db_session.refresh(repository)
    assert repository.analysis_enabled is True


# ====================================================== DELETE /repositories/{id} ==


def test_delete_removes_the_repository_and_then_404s(
    admin_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """204 with no body, the row gone, and the id no longer resolvable."""
    repository_id = repository.id

    deleted = admin_client.delete(_url(repository_id))

    assert deleted.status_code == 204
    assert deleted.content == b""

    assert db_session.get(Repository, repository_id) is None
    assert admin_client.get(_url(repository_id)).status_code == 404


def test_delete_cascades_to_the_repositorys_analysis_rows(
    admin_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
    source_file: Any,
) -> None:
    """The delete takes the snapshot with it rather than orphaning it."""
    version_id = repository_version.id

    response = admin_client.delete(_url(repository.id))

    assert response.status_code == 204
    db_session.expire_all()
    assert db_session.get(RepositoryVersion, version_id) is None


def test_delete_requires_admin(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
) -> None:
    """Deletion is irreversible, so a member cannot do it."""
    response = authed_client.delete(_url(repository.id))

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "permission_denied"
    assert db_session.get(Repository, repository.id) is not None


# ================================================ GET /repositories/{id}/health ==


def test_health_of_an_unindexed_repository_is_the_zeroed_scorecard(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """A repository with no index answers "nothing measured yet", not a 404."""
    response = authed_client.get(_url(repository.id, "/health"))

    assert response.status_code == 200
    health = RepositoryHealth.model_validate(response.json())
    assert health.repository_id == repository.id
    assert health.health_score == 0.0
    assert health.risk_score == 0.0
    assert health.complexity_score == 0.0
    assert health.security_score == 0.0
    assert health.test_score == 0.0
    assert health.files == 0
    assert health.symbols == 0
    assert health.dependencies == 0
    assert health.high_risk_modules == []
    assert health.trend == []


def test_health_scores_an_indexed_snapshot_from_stored_evidence(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
    source_file: Any,
) -> None:
    """Four components, mixed by ``HEALTH_WEIGHTS``, all derived from rows on disk.

    The snapshot is built so every component is predictable: four files of which one is
    a test (a ratio of exactly ``HEALTHY_TEST_FILE_RATIO``), two symbols whose recorded
    complexity is below the high-complexity threshold, and no pull-request analyses at
    all -- which is "nothing has gone wrong yet", not a clean bill of health.
    """
    second = make_file(db_session, version=repository_version, path="src/payments/api.py")
    make_file(db_session, version=repository_version, path="src/payments/model.py")
    make_file(
        db_session,
        version=repository_version,
        path="tests/test_payments.py",
        is_test=True,
    )

    hot = make_symbol(db_session, version=repository_version, file=source_file, name="charge")
    cool = make_symbol(db_session, version=repository_version, file=second, name="refund")
    make_symbol_metrics(db_session, symbol=hot, cyclomatic_complexity=8)
    make_symbol_metrics(db_session, symbol=cool, cyclomatic_complexity=2)

    make_file_metrics(db_session, file=source_file, hotspot_score=85.0, complexity=31)
    make_file_metrics(db_session, file=second, hotspot_score=20.0, complexity=4)

    response = authed_client.get(_url(repository.id, "/health"))

    assert response.status_code == 200
    health = RepositoryHealth.model_validate(response.json())

    assert health.files == 4
    assert health.symbols == 2
    assert health.dependencies == 0

    # One test file in four is exactly the healthy ratio, so the component saturates.
    assert health.test_score == 100.0
    # No analyses => no security or risk evidence either way.
    assert health.security_score == 100.0
    assert health.risk_score == 0.0

    # avg(8, 2) = 5 of a 15.0 saturation, and neither symbol is >= 10, so:
    # 100 * (0.6 * 0/2 + 0.4 * 5/15) = 13.33
    assert health.complexity_score == pytest.approx(13.33, abs=0.01)

    expected = (
        HEALTH_WEIGHTS["risk"] * (100.0 - health.risk_score)
        + HEALTH_WEIGHTS["complexity"] * (100.0 - health.complexity_score)
        + HEALTH_WEIGHTS["tests"] * health.test_score
        + HEALTH_WEIGHTS["security"] * health.security_score
    )
    assert health.health_score == pytest.approx(round(expected, 2), abs=0.01)

    # Only the file scoring at or above the alert threshold is counted.
    assert HOTSPOT_ALERT_SCORE == 60.0
    assert health.hotspot_count == 1
    assert [module.path for module in health.high_risk_modules] == [
        "src/payments/service.py",
        "src/payments/api.py",
    ]
    assert health.high_risk_modules[0].risk_score == pytest.approx(85.0)
    assert "complexity 31" in (health.high_risk_modules[0].reason or "")


def test_health_penalises_security_findings_and_plots_a_trend(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
    pull_request: Any,
) -> None:
    """Security is scored from what analyses actually found; the trend is one point a day."""
    completed_at = datetime(2026, 3, 4, 9, 30, tzinfo=UTC)
    make_pr_analysis(
        db_session,
        pull_request=pull_request,
        repository=repository,
        status=AnalysisStatus.COMPLETED,
        risk_score=40.0,
        signals={"security_findings": 2, "critical_security_findings": 1},
        completed_at=completed_at,
    )

    response = authed_client.get(_url(repository.id, "/health"))

    assert response.status_code == 200
    health = RepositoryHealth.model_validate(response.json())

    # 1 critical * 20 + (2 - 1) other * 5 = 25 points off.
    assert health.security_score == 75.0
    assert health.risk_score == 40.0

    assert len(health.trend) == 1
    point = health.trend[0]
    assert point.date.astimezone(UTC).date() == completed_at.date()
    assert point.risk_score == 40.0
    assert point.health_score == 60.0
    assert point.pr_count == 1


def test_health_ignores_an_analysis_that_never_completed(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
    pull_request: Any,
) -> None:
    """A failed run has no score to plot and must not drag the scorecard around."""
    make_pr_analysis(
        db_session,
        pull_request=pull_request,
        repository=repository,
        status=AnalysisStatus.FAILED,
        risk_score=99.0,
        signals={"security_findings": 9, "critical_security_findings": 9},
    )

    response = authed_client.get(_url(repository.id, "/health"))

    assert response.status_code == 200
    health = RepositoryHealth.model_validate(response.json())
    assert health.risk_score == 0.0
    assert health.security_score == 100.0
    assert health.trend == []


# ============================================== GET /repositories/{id}/hotspots ==


def test_hotspots_are_ranked_worst_first_and_banded(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
    source_file: Any,
) -> None:
    """Ranking is by score descending, and ``risk_level`` uses the risk engine's bands."""
    middle = make_file(db_session, version=repository_version, path="src/payments/api.py")
    quiet = make_file(db_session, version=repository_version, path="src/payments/util.py")
    make_file_metrics(db_session, file=source_file, hotspot_score=91.5, complexity=40)
    make_file_metrics(db_session, file=middle, hotspot_score=62.0, complexity=12)
    make_file_metrics(db_session, file=quiet, hotspot_score=4.0, complexity=1)

    response = authed_client.get(_url(repository.id, "/hotspots"))

    assert response.status_code == 200
    rows = [HotspotRead.model_validate(item) for item in response.json()]
    assert [row.path for row in rows] == [
        "src/payments/service.py",
        "src/payments/api.py",
        "src/payments/util.py",
    ]
    assert [row.hotspot_score for row in rows] == [91.5, 62.0, 4.0]
    assert [row.risk_level for row in rows] == [
        RiskLevel.CRITICAL,
        RiskLevel.HIGH,
        RiskLevel.LOW,
    ]
    assert rows[0].language is Language.PYTHON
    assert rows[0].file_id == source_file.id


def test_hotspots_honour_limit_and_min_score(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
    source_file: Any,
) -> None:
    """Both query parameters narrow the ranked table."""
    middle = make_file(db_session, version=repository_version, path="src/payments/api.py")
    quiet = make_file(db_session, version=repository_version, path="src/payments/util.py")
    make_file_metrics(db_session, file=source_file, hotspot_score=91.5)
    make_file_metrics(db_session, file=middle, hotspot_score=62.0)
    make_file_metrics(db_session, file=quiet, hotspot_score=4.0)

    limited = authed_client.get(_url(repository.id, "/hotspots"), params={"limit": 1})
    filtered = authed_client.get(_url(repository.id, "/hotspots"), params={"min_score": 50})

    assert [row["path"] for row in limited.json()] == ["src/payments/service.py"]
    assert [row["path"] for row in filtered.json()] == [
        "src/payments/service.py",
        "src/payments/api.py",
    ]


@pytest.mark.parametrize(
    "params",
    [
        pytest.param({"limit": 0}, id="limit-below-one"),
        pytest.param({"limit": MAX_HOTSPOT_LIMIT + 1}, id="limit-above-ceiling"),
        pytest.param({"min_score": -1}, id="score-below-zero"),
        pytest.param({"min_score": 101}, id="score-above-one-hundred"),
    ],
)
def test_hotspots_reject_out_of_range_query_parameters(
    authed_client: TestClient,
    repository: Repository,
    params: dict[str, Any],
) -> None:
    """The dashboard renders a ranked table, not a file listing; the bounds are enforced."""
    response = authed_client.get(_url(repository.id, "/hotspots"), params=params)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_hotspots_of_an_unindexed_repository_is_an_empty_list(
    authed_client: TestClient,
    repository: Repository,
) -> None:
    """An empty ranking -- not a 404 -- keeps the dashboard renderable."""
    response = authed_client.get(_url(repository.id, "/hotspots"))

    assert response.status_code == 200
    assert response.json() == []


def test_hotspot_default_limit_is_the_documented_one(
    authed_client: TestClient,
    db_session: Session,
    repository: Repository,
    repository_version: RepositoryVersion,
) -> None:
    """Omitting ``?limit`` returns at most :data:`DEFAULT_HOTSPOT_LIMIT` rows."""
    for index in range(DEFAULT_HOTSPOT_LIMIT + 5):
        crowded = make_file(
            db_session,
            version=repository_version,
            path=f"src/crowd/file_{index:02d}.py",
        )
        make_file_metrics(db_session, file=crowded, hotspot_score=float(index))

    response = authed_client.get(_url(repository.id, "/hotspots"))

    assert response.status_code == 200
    assert len(response.json()) == DEFAULT_HOTSPOT_LIMIT


# ==================================================================== tenancy ==


@pytest.mark.parametrize(("method", "suffix", "body"), SCOPED_ROUTES)
def test_another_organization_gets_404_on_every_scoped_route(
    other_org_client: TestClient,
    db_session: Session,
    repository: Repository,
    other_org_user: User,
    method: str,
    suffix: str,
    body: dict[str, Any] | None,
) -> None:
    """A foreign repository id is absent, on every verb and every sub-resource.

    ``other_org_user`` is an **owner** of their own tenant, so a 403 from a role check
    can never be what produces this result -- it has to come from the tenant filter.
    """
    response = other_org_client.request(method, _url(repository.id, suffix), json=body)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"

    db_session.expire_all()
    assert db_session.get(Repository, repository.id) is not None


def test_a_foreign_repository_is_indistinguishable_from_an_absent_one(
    other_org_client: TestClient,
    repository: Repository,
) -> None:
    """The two 404 bodies differ only in the id the caller themselves supplied."""
    absent_id = uuid.uuid4()

    foreign = other_org_client.get(_url(repository.id))
    absent = other_org_client.get(_url(absent_id))

    assert foreign.status_code == absent.status_code == 404
    foreign_error = foreign.json()["error"]
    absent_error = absent.json()["error"]

    assert foreign_error["code"] == absent_error["code"]
    assert foreign_error["message"] == absent_error["message"]
    assert foreign_error["status_code"] == absent_error["status_code"]
    assert foreign_error["details"]["resource"] == absent_error["details"]["resource"]
    assert foreign_error["details"]["id"] == str(repository.id)
    assert absent_error["details"]["id"] == str(absent_id)


def test_another_organization_cannot_connect_over_a_foreign_full_name(
    other_org_client: TestClient,
    db_session: Session,
    repository: Repository,
    other_org: Organization,
) -> None:
    """Connecting the same ``full_name`` from another tenant makes a *separate* row.

    The unique constraints are per organization, so this must succeed -- and must not
    touch, rename or adopt the first tenant's repository.
    """
    response = other_org_client.post(
        REPOSITORIES_URL,
        json={"full_name": repository.full_name},
    )

    assert response.status_code == 201
    created = RepositoryRead.model_validate(response.json())
    assert created.id != repository.id
    assert created.organization_id == other_org.id

    db_session.expire_all()
    untouched = db_session.get(Repository, repository.id)
    assert untouched is not None
    assert untouched.organization_id != other_org.id


def test_listing_never_widens_when_a_second_tenant_exists(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
    other_org: Organization,
) -> None:
    """Twenty foreign repositories do not change the caller's totals by one row."""
    make_repository(db_session, organization=org, full_name="acme-eng/only-mine")
    for index in range(20):
        make_repository(db_session, organization=other_org, full_name=f"globex/x-{index}")

    response = authed_client.get(REPOSITORIES_URL, params={"page_size": 100})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert _full_names(body) == ["acme-eng/only-mine"]


def test_last_indexed_columns_are_reported_verbatim(
    authed_client: TestClient,
    db_session: Session,
    org: Organization,
) -> None:
    """``last_indexed_at`` / ``last_indexed_sha`` are read straight off the row."""
    stamp = datetime.now(UTC) - timedelta(hours=3)
    indexed = make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/indexed",
        last_indexed_at=stamp,
        last_indexed_sha="a" * 40,
    )

    response = authed_client.get(_url(indexed.id))

    assert response.status_code == 200
    detail = RepositoryDetail.model_validate(response.json())
    assert detail.last_indexed_sha == "a" * 40
    assert detail.last_indexed_at is not None
    assert abs((detail.last_indexed_at - stamp).total_seconds()) < 1.0
