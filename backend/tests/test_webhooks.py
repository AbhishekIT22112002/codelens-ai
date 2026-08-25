"""``POST /webhooks/github`` -- the unauthenticated, signature-verified front door.

Everything CodeLens ever does to a customer's code starts at this endpoint, and it is the
only one that accepts a request with no bearer token. Five properties are load-bearing,
and each has its own test below:

**1. The HMAC is checked against the raw bytes.** ``verify_signature`` is given the body
exactly as it arrived. The test that matters here is not "a good signature passes" -- it
is that a body which *re-serialises differently* (whitespace, key order) still verifies
when signed over the wire form, and is **rejected** when the signature was computed over
the re-serialised form. That is the difference between a correct implementation and one
where someone "fixed" a mismatch by verifying ``json.dumps(json.loads(body))``.

**2. Verification fails closed.** With no ``GITHUB_WEBHOOK_SECRET`` every delivery is
401. An unauthenticated webhook would let anyone make CodeLens clone and analyse
arbitrary repositories inside someone else's tenant.

**3. Deliveries are idempotent on ``X-GitHub-Delivery``.** GitHub's guarantee is *at
least* once. A redelivery must enqueue exactly **one** job in total -- a second one is a
duplicate-comment bug and a duplicated LLM bill.

**4. A rejected delivery writes nothing.** A bad signature must leave no ``webhook_events``
row and no ``analysis_jobs`` row, or a forged request would still poison the idempotency
table.

**5. Unknown events are acknowledged, not rejected.** A 4xx/5xx on an event CodeLens does
not handle racks up consecutive failures on the App's webhook and eventually gets it
disabled -- breaking the events that *do* work. So ``check_suite`` answers 200 with
``status="ignored"``.

Two seams are redirected for these tests. The endpoint owns its own transaction through
``app.core.db.session_scope`` rather than the request-scoped ``get_db``, so that name is
pointed at the test's transactional session; and ``app.workers.tasks`` is recorded rather
than dispatched, because the assertion that matters is *how many* jobs were enqueued.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1 import webhooks as webhook_routes
from app.api.v1.webhooks import (
    STATUS_ACCEPTED,
    STATUS_DUPLICATE,
    STATUS_IGNORED,
    STATUS_INVALID,
    STATUS_QUEUED,
)
from app.core.config import settings
from app.models import (
    AnalysisJob,
    GitHubInstallation,
    Organization,
    PullRequest,
    Repository,
    WebhookEvent,
)
from app.models.enums import JobType, PullRequestStatus
from app.schemas.github import WebhookAck
from tests import factories
from tests.conftest import StubGitHub

WEBHOOK_URL = "/api/v1/webhooks/github"

#: GitHub's numeric id for the repository the fixtures below describe.
GITHUB_REPO_ID = 606_060

#: Head and base commits used by every pull-request payload here.
HEAD_SHA = "a1" * 20
BASE_SHA = "b2" * 20


# ============================================================== the seams ==


@pytest.fixture()
def route_session(monkeypatch: pytest.MonkeyPatch, db_session: Session) -> Session:
    """Point the endpoint's ``session_scope`` at the test's transactional session.

    ``github_webhook`` is ``async def`` and therefore holds no request-scoped ``Session``:
    it hands the blocking work to a threadpool, which opens its own transaction through
    :func:`app.core.db.session_scope` and commits it. Overriding ``get_db`` -- which is
    all :func:`override_db` does -- would therefore miss this route entirely, and the
    webhook would write to the real database outside the test's transaction.

    The replacement yields the test session, so the endpoint's ``commit()`` releases a
    SAVEPOINT and the whole delivery is rolled back with the test.

    Returns:
        The same session as :func:`db_session`, for assertions.
    """

    @contextlib.contextmanager
    def _scope() -> Iterator[Session]:
        yield db_session

    monkeypatch.setattr(webhook_routes, "session_scope", _scope)
    return db_session


@pytest.fixture()
def dispatches(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Record what the endpoint enqueues instead of reaching the broker.

    Both dispatch helpers are imported *inside* the functions that use them, so patching
    the attributes on ``app.workers.tasks`` is what the route resolves at call time.

    Returns:
        ``{"jobs": [(job_id, job_type), ...], "syncs": [installation_id, ...]}``.
    """
    from app.workers import tasks as tasks_module

    recorded: dict[str, list[Any]] = {"jobs": [], "syncs": []}

    def _dispatch_job_id(job_id: Any, job_type: Any, **_: Any) -> str:
        recorded["jobs"].append((str(job_id), job_type))
        return f"celery-task-{len(recorded['jobs'])}"

    def _sync_delay(installation_id: Any, *_: Any, **__: Any) -> None:
        recorded["syncs"].append(str(installation_id))

    monkeypatch.setattr(tasks_module, "dispatch_job_id", _dispatch_job_id)
    monkeypatch.setattr(tasks_module.sync_installation, "delay", _sync_delay)
    return recorded


@pytest.fixture()
def webhook_secret(stub_github: StubGitHub) -> str:
    """Configure ``GITHUB_WEBHOOK_SECRET`` for this test and return it.

    ``StubGitHub.enable`` is the sanctioned way to make the App look configured, and
    ``stub_github.sign`` signs with whatever it set -- so the two can never drift apart.
    """
    stub_github.enable()
    return settings.github_webhook_secret


@pytest.fixture()
def installed_repository(
    db_session: Session,
    org: Organization,
    github_installation: GitHubInstallation,
) -> Repository:
    """A repository owned by :func:`org` and covered by :func:`github_installation`.

    The webhook resolves its tenant *only* through the installation, so a repository that
    is not linked to one is unreachable from a delivery.
    """
    repository = factories.make_repository(
        db_session,
        organization=org,
        full_name="acme-eng/checkout",
        github_repo_id=GITHUB_REPO_ID,
    )
    repository.installation_id = github_installation.id
    db_session.flush()
    return repository


# =============================================================== payloads ==


def _repository_block(repository: Repository) -> dict[str, Any]:
    """The ``repository`` object GitHub nests in every repository-scoped delivery."""
    return {
        "id": repository.github_repo_id,
        "name": repository.name,
        "full_name": repository.full_name,
        "private": repository.is_private,
        "default_branch": repository.default_branch,
        "clone_url": repository.clone_url,
        "html_url": repository.html_url,
        "language": "Python",
        "owner": {"login": repository.owner},
    }


def _pull_request_payload(
    repository: Repository,
    installation: GitHubInstallation,
    *,
    action: str = "opened",
    number: int = 41,
    draft: bool = False,
    state: str = "open",
    head_sha: str = HEAD_SHA,
    merged: bool = False,
) -> dict[str, Any]:
    """A ``pull_request`` delivery body shaped like GitHub's."""
    return {
        "action": action,
        "number": number,
        "installation": {"id": installation.installation_id},
        "repository": _repository_block(repository),
        "pull_request": {
            "id": 700_000 + number,
            "number": number,
            "title": "Charge cards in minor units",
            "body": "Switches the ledger to integer minor units.",
            "state": state,
            "draft": draft,
            "merged": merged,
            "user": {"login": "octocat", "avatar_url": "https://avatars.example.test/o.png"},
            "base": {"ref": repository.default_branch, "sha": BASE_SHA},
            "head": {"ref": "feature/minor-units", "sha": head_sha},
            "html_url": f"{repository.html_url}/pull/{number}",
            "created_at": "2026-08-01T09:00:00Z",
            "additions": 42,
            "deletions": 7,
            "changed_files": 3,
        },
    }


def _headers(
    stub_github: StubGitHub,
    body: bytes,
    *,
    event: str = "pull_request",
    delivery_id: str = "11111111-2222-3333-4444-555555555555",
    signature: str | None = None,
    omit_signature: bool = False,
    omit_delivery: bool = False,
) -> dict[str, str]:
    """Build the ``X-GitHub-*`` headers, signing ``body`` unless told otherwise."""
    headers = {"X-GitHub-Event": event, "Content-Type": "application/json"}
    if not omit_delivery:
        headers["X-GitHub-Delivery"] = delivery_id
    if not omit_signature:
        headers["X-Hub-Signature-256"] = signature or stub_github.sign(body)
    return headers


def _post(
    client: TestClient,
    stub_github: StubGitHub,
    payload: dict[str, Any] | bytes,
    **header_kwargs: Any,
) -> Any:
    """Serialise, sign and POST one delivery."""
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
    return client.post(
        WEBHOOK_URL, content=body, headers=_headers(stub_github, body, **header_kwargs)
    )


def _jobs(db: Session) -> list[AnalysisJob]:
    """Every analysis job currently on disk."""
    return list(db.execute(select(AnalysisJob)).scalars().all())


def _deliveries(db: Session) -> list[WebhookEvent]:
    """Every recorded webhook delivery."""
    return list(db.execute(select(WebhookEvent)).scalars().all())


# ========================================================== the happy path ==


def test_signed_pull_request_opened_queues_exactly_one_analysis(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """A correctly signed ``pull_request.opened`` is accepted and enqueues one job."""
    payload = _pull_request_payload(installed_repository, github_installation)

    response = _post(client, stub_github, payload)

    assert response.status_code == 200
    ack = WebhookAck.model_validate(response.json())
    assert ack.status == STATUS_QUEUED
    assert ack.event == "pull_request"
    assert ack.job_id is not None

    jobs = _jobs(route_session)
    assert [job.id for job in jobs] == [ack.job_id]
    assert jobs[0].job_type is JobType.PULL_REQUEST_ANALYSIS
    assert jobs[0].commit_sha == HEAD_SHA
    assert jobs[0].base_sha == BASE_SHA
    assert dispatches["jobs"] == [(str(ack.job_id), JobType.PULL_REQUEST_ANALYSIS)]


def test_the_delivery_needs_no_bearer_token(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """GitHub cannot present a token; the HMAC over the raw body is the authentication."""
    payload = _pull_request_payload(installed_repository, github_installation)

    response = _post(client, stub_github, payload)

    assert "authorization" not in {key.lower() for key in client.headers}
    assert response.status_code == 200


def test_the_pull_request_is_mirrored_into_the_installations_tenant(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
    org: Organization,
) -> None:
    """The repository row is written under the installation's organization, never the payload's."""
    payload = _pull_request_payload(installed_repository, github_installation, number=57)

    _post(client, stub_github, payload)

    mirrored = route_session.execute(
        select(PullRequest).where(PullRequest.number == 57)
    ).scalar_one()
    assert mirrored.repository_id == installed_repository.id
    assert installed_repository.organization_id == org.id
    assert mirrored.head_sha == HEAD_SHA
    assert mirrored.status is PullRequestStatus.OPEN


# ================================================= signature verification ==


def test_a_wrong_signature_is_rejected_and_writes_nothing(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """401, no job, no delivery row -- a forged request cannot poison the idempotency table."""
    payload = _pull_request_payload(installed_repository, github_installation)
    forged = "sha256=" + "0" * 64

    response = _post(client, stub_github, payload, signature=forged)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_signature"
    assert _jobs(route_session) == []
    assert _deliveries(route_session) == []
    assert dispatches["jobs"] == []


def test_a_signature_from_the_wrong_secret_is_rejected(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """A well-formed HMAC over the right body with the wrong key still fails."""
    payload = _pull_request_payload(installed_repository, github_installation)
    body = json.dumps(payload).encode("utf-8")
    wrong = hmac.new(b"not-the-webhook-secret", body, hashlib.sha256).hexdigest()

    response = _post(client, stub_github, body, signature=f"sha256={wrong}")

    assert response.status_code == 401
    assert _jobs(route_session) == []


def test_a_missing_signature_header_is_rejected(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """No header is not "unsigned, therefore trusted"; it is a 401."""
    payload = _pull_request_payload(installed_repository, github_installation)

    response = _post(client, stub_github, payload, omit_signature=True)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_signature"
    assert _jobs(route_session) == []
    assert dispatches["jobs"] == []


@pytest.mark.parametrize(
    "header",
    [
        "deadbeef",
        "sha1=" + "0" * 40,
        "sha256=",
        "sha256=nothexnothexnothexnothexnothexnothexnothexnothexnothexnothexnot",
        "sha256=" + "0" * 63,
    ],
    ids=["no-prefix", "wrong-algorithm", "empty-digest", "non-hex", "short-digest"],
)
def test_a_malformed_signature_header_is_rejected(
    header: str,
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """Every malformed shape is "not verified", and none of them raises."""
    payload = _pull_request_payload(installed_repository, github_installation)

    response = _post(client, stub_github, payload, signature=header)

    assert response.status_code == 401
    assert _jobs(route_session) == []


def test_the_signature_is_verified_against_the_raw_body_not_a_reserialisation(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """A body that re-serialises differently still verifies -- over the bytes GitHub sent.

    The wire body here is deliberately not what ``json.dumps`` would produce: the keys are
    in a different order and the separators carry extra whitespace. Verification must
    succeed anyway, because it is computed over the bytes as received.
    """
    payload = _pull_request_payload(installed_repository, github_installation)
    wire_body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    assert wire_body != json.dumps(payload).encode("utf-8"), "the test body must differ"

    response = _post(client, stub_github, wire_body)

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_QUEUED
    assert len(_jobs(route_session)) == 1


def test_a_signature_over_the_reserialised_body_is_rejected(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """The inverse, and the one that catches a "helpful" ``json.dumps(json.loads(body))``.

    The signature is computed over the *canonical* form while the wire body keeps its
    original spacing. An implementation that normalises before verifying would accept
    this; the correct one rejects it.
    """
    payload = _pull_request_payload(installed_repository, github_installation)
    wire_body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    canonical = json.dumps(json.loads(wire_body), separators=(",", ":")).encode("utf-8")
    assert canonical != wire_body

    response = _post(client, stub_github, wire_body, signature=stub_github.sign(canonical))

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_signature"
    assert _jobs(route_session) == []
    assert dispatches["jobs"] == []


def test_verification_fails_closed_when_no_secret_is_configured(
    client: TestClient,
    stub_github: StubGitHub,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """With ``GITHUB_WEBHOOK_SECRET`` unset every delivery is 401, signed or not.

    Note the absence of the :func:`webhook_secret` fixture: the suite's default really is
    an empty secret, so this exercises the deployed failure mode rather than a simulated
    one. Failing *open* here would let anyone make CodeLens clone and analyse an arbitrary
    repository inside someone else's tenant.
    """
    assert settings.github_webhook_secret == ""
    payload = _pull_request_payload(installed_repository, github_installation)
    body = json.dumps(payload).encode("utf-8")
    signed_with_nothing = hmac.new(b"", body, hashlib.sha256).hexdigest()

    response = _post(client, stub_github, body, signature=f"sha256={signed_with_nothing}")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_signature"
    assert _jobs(route_session) == []
    assert _deliveries(route_session) == []


# ============================================================ idempotency ==


def test_the_same_delivery_id_twice_enqueues_exactly_one_job(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """GitHub retries on timeouts; a redelivery must not double-analyse or double-comment."""
    payload = _pull_request_payload(installed_repository, github_installation)
    delivery = "redelivered-0001"

    first = _post(client, stub_github, payload, delivery_id=delivery)
    second = _post(client, stub_github, payload, delivery_id=delivery)

    assert first.status_code == second.status_code == 200
    assert first.json()["status"] == STATUS_QUEUED
    assert second.json()["status"] == STATUS_DUPLICATE
    assert second.json()["delivery_id"] == delivery
    assert len(_jobs(route_session)) == 1
    assert len(dispatches["jobs"]) == 1
    assert len(_deliveries(route_session)) == 1


def test_a_new_delivery_for_an_already_analysed_commit_reuses_the_job(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """Below the delivery key, the *job* key collapses duplicates too (ADR-0007).

    ``synchronize`` fires on every push, and GitHub sometimes sends a fresh delivery id
    describing a head commit that has already been queued. The second delivery is genuinely
    new -- so it is processed -- but it must land on the same job row.
    """
    opened = _pull_request_payload(installed_repository, github_installation)
    synchronized = _pull_request_payload(
        installed_repository,
        github_installation,
        action="synchronize",
    )

    first = _post(client, stub_github, opened, delivery_id="delivery-a")
    second = _post(client, stub_github, synchronized, delivery_id="delivery-b")

    assert first.json()["status"] == STATUS_QUEUED
    assert second.json()["status"] == STATUS_QUEUED
    assert first.json()["job_id"] == second.json()["job_id"]
    assert len(_jobs(route_session)) == 1
    assert len(_deliveries(route_session)) == 2


def test_a_delivery_without_an_id_is_refused_as_invalid(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """No ``X-GitHub-Delivery`` means no idempotency key, so processing it could duplicate."""
    payload = _pull_request_payload(installed_repository, github_installation)

    response = _post(client, stub_github, payload, omit_delivery=True)

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_INVALID
    assert _jobs(route_session) == []
    assert dispatches["jobs"] == []


# ================================================ acknowledged, not queued ==


def test_ping_is_acknowledged(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
) -> None:
    """The ``ping`` GitHub sends when a webhook is first configured answers 200."""
    response = _post(
        client,
        stub_github,
        {"zen": "Design for failure.", "hook_id": 987},
        event="ping",
        delivery_id="ping-1",
    )

    assert response.status_code == 200
    ack = WebhookAck.model_validate(response.json())
    assert ack.status == STATUS_ACCEPTED
    assert ack.event == "ping"
    assert ack.job_id is None
    assert dispatches["jobs"] == []


def test_an_unknown_event_type_is_ignored_with_200(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
) -> None:
    """A 4xx here would count against the App's webhook health and eventually disable it.

    ``check_suite`` is a real subscription CodeLens does not implement, so it is the
    honest example: recorded for audit, acknowledged, and dropped.
    """
    response = _post(
        client,
        stub_github,
        {"action": "requested", "check_suite": {"id": 5}},
        event="check_suite",
        delivery_id="unknown-1",
    )

    assert response.status_code == 200
    ack = WebhookAck.model_validate(response.json())
    assert ack.status == STATUS_IGNORED
    assert ack.event == "check_suite"
    assert ack.job_id is None
    assert [row.event_type for row in _deliveries(route_session)] == ["check_suite"]
    assert dispatches["jobs"] == []


def test_a_closed_pull_request_updates_state_without_queueing(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """There is no new code to review when a pull request closes."""
    payload = _pull_request_payload(
        installed_repository,
        github_installation,
        action="closed",
        state="closed",
        merged=True,
        number=63,
    )

    response = _post(client, stub_github, payload, delivery_id="closed-1")

    assert response.json()["status"] == STATUS_ACCEPTED
    assert _jobs(route_session) == []
    mirrored = route_session.execute(
        select(PullRequest).where(PullRequest.number == 63)
    ).scalar_one()
    assert mirrored.status is PullRequestStatus.MERGED


def test_a_draft_pull_request_is_not_analysed(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """Drafts are opt-in per repository; by default they cost nothing."""
    payload = _pull_request_payload(installed_repository, github_installation, draft=True)

    response = _post(client, stub_github, payload, delivery_id="draft-1")

    assert response.json()["status"] == STATUS_ACCEPTED
    assert _jobs(route_session) == []


def test_a_repository_with_analysis_disabled_is_not_analysed(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """The per-repository opt-out is honoured on the webhook path, not just the API."""
    installed_repository.analysis_enabled = False
    route_session.flush()
    payload = _pull_request_payload(installed_repository, github_installation)

    response = _post(client, stub_github, payload, delivery_id="disabled-1")

    assert response.json()["status"] == STATUS_ACCEPTED
    assert _jobs(route_session) == []
    assert dispatches["jobs"] == []


def test_a_delivery_from_an_unknown_installation_writes_no_repository(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    org: Organization,
    github_installation: GitHubInstallation,
    db_session: Session,
) -> None:
    """Tenant isolation on the webhook path: no known installation, no organization.

    The delivery is signed by whoever holds the webhook secret, but it names an
    installation CodeLens has never seen. Guessing a tenant would write a stranger's
    repository -- and later their code -- into somebody else's organization.
    """
    stranger = factories.make_repository(
        db_session,
        organization=org,
        full_name="stranger/secrets",
        github_repo_id=999_999,
    )
    payload = _pull_request_payload(stranger, github_installation)
    payload["installation"] = {"id": 8_675_309}

    response = _post(client, stub_github, payload, delivery_id="stranger-1")

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_ACCEPTED
    assert _jobs(route_session) == []
    assert dispatches["jobs"] == []


# ================================================= installations and push ==


def test_an_installation_created_event_is_handled_and_triggers_a_sync(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
) -> None:
    """Installation payloads describe repositories sparsely, so the real list is fetched after."""
    payload = {
        "action": "created",
        "installation": {
            "id": 51_515_151,
            "account": {"login": "globex-eng", "id": 4242, "type": "Organization"},
            "target_type": "Organization",
            "permissions": {"contents": "read", "pull_requests": "write"},
            "events": ["pull_request", "push"],
            "repository_selection": "all",
        },
        "repositories": [{"id": 1, "name": "hammer", "full_name": "globex-eng/hammer"}],
    }

    response = _post(client, stub_github, payload, event="installation", delivery_id="inst-1")

    assert response.status_code == 200
    ack = WebhookAck.model_validate(response.json())
    assert ack.status == STATUS_ACCEPTED
    assert ack.job_id is None
    assert dispatches["syncs"] == ["51515151"]

    stored = route_session.execute(
        select(GitHubInstallation).where(GitHubInstallation.installation_id == 51_515_151)
    ).scalar_one()
    assert stored.account_login == "globex-eng"


def test_an_installation_deleted_event_deactivates_its_repositories(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """Uninstalling soft-deletes rather than dropping rows, so past analyses stay readable."""
    payload = {
        "action": "deleted",
        "installation": {"id": github_installation.installation_id},
    }

    response = _post(client, stub_github, payload, event="installation", delivery_id="inst-del")

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_ACCEPTED
    route_session.refresh(github_installation)
    route_session.refresh(installed_repository)
    assert github_installation.deleted_at is not None
    assert installed_repository.is_active is False


def test_installation_repositories_added_connects_the_repository(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    github_installation: GitHubInstallation,
    org: Organization,
) -> None:
    """``installation_repositories`` upserts under the installation's tenant, then syncs."""
    payload = {
        "action": "added",
        "installation": {"id": github_installation.installation_id},
        "repositories_added": [
            {"id": 313_131, "name": "invoices", "full_name": "acme-eng/invoices", "private": True}
        ],
        "repositories_removed": [],
    }

    response = _post(
        client,
        stub_github,
        payload,
        event="installation_repositories",
        delivery_id="inst-repos-1",
    )

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_ACCEPTED
    connected = route_session.execute(
        select(Repository).where(Repository.github_repo_id == 313_131)
    ).scalar_one()
    assert connected.organization_id == org.id
    assert connected.installation_id == github_installation.id
    assert dispatches["syncs"] == [str(github_installation.installation_id)]


def test_installation_repositories_removed_deactivates_the_repository(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """A repository the installation no longer covers is deactivated, not deleted."""
    payload = {
        "action": "removed",
        "installation": {"id": github_installation.installation_id},
        "repositories_added": [],
        "repositories_removed": [
            {
                "id": installed_repository.github_repo_id,
                "name": installed_repository.name,
                "full_name": installed_repository.full_name,
            }
        ],
    }

    response = _post(
        client,
        stub_github,
        payload,
        event="installation_repositories",
        delivery_id="inst-repos-2",
    )

    assert response.status_code == 200
    route_session.refresh(installed_repository)
    assert installed_repository.is_active is False


def test_a_push_to_the_default_branch_refreshes_the_baseline_index(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """Pull-request analysis diffs against the baseline, so the baseline has to keep up."""
    payload = {
        "ref": f"refs/heads/{installed_repository.default_branch}",
        "after": "c3" * 20,
        "deleted": False,
        "installation": {"id": github_installation.installation_id},
        "repository": _repository_block(installed_repository),
    }

    response = _post(client, stub_github, payload, event="push", delivery_id="push-1")

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_QUEUED
    jobs = _jobs(route_session)
    assert [job.job_type for job in jobs] == [JobType.REPOSITORY_INDEX]
    assert jobs[0].commit_sha == "c3" * 20


def test_a_push_to_a_side_branch_is_ignored(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
    installed_repository: Repository,
    github_installation: GitHubInstallation,
) -> None:
    """Pull-request events already cover every other ref; indexing them again is waste."""
    payload = {
        "ref": "refs/heads/feature/minor-units",
        "after": "c4" * 20,
        "deleted": False,
        "installation": {"id": github_installation.installation_id},
        "repository": _repository_block(installed_repository),
    }

    response = _post(client, stub_github, payload, event="push", delivery_id="push-2")

    assert response.json()["status"] == STATUS_ACCEPTED
    assert _jobs(route_session) == []


# ================================================== unusable but verified ==


def test_a_malformed_json_body_with_a_valid_signature_does_not_500(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
) -> None:
    """Correctly signed but unparseable: retrying cannot help, so acknowledge and log."""
    body = b'{"action": "opened", "repository": '

    response = _post(client, stub_github, body, delivery_id="broken-1")

    assert response.status_code == 200
    ack = WebhookAck.model_validate(response.json())
    assert ack.status == STATUS_INVALID
    assert ack.event == "pull_request"
    assert ack.job_id is None
    assert _jobs(route_session) == []


def test_a_json_body_that_is_not_an_object_does_not_500(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
) -> None:
    """A signed JSON *array* is valid JSON and still not a GitHub delivery."""
    response = _post(client, stub_github, b'["not", "an", "object"]', delivery_id="array-1")

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_INVALID


def test_an_empty_body_with_a_valid_signature_does_not_500(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
) -> None:
    """An empty body verifies (the HMAC of no bytes) and must still be handled gracefully.

    It parses to an empty payload, which names no installation -- so there is no tenant to
    attach anything to, and the delivery is acknowledged with nothing queued.
    """
    response = _post(client, stub_github, b"", delivery_id="empty-1")

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_ACCEPTED
    assert _jobs(route_session) == []
    assert dispatches["jobs"] == []


def test_a_delivery_without_an_event_header_is_invalid_not_a_crash(
    client: TestClient,
    stub_github: StubGitHub,
    webhook_secret: str,
    route_session: Session,
    dispatches: dict[str, list[Any]],
) -> None:
    """``X-GitHub-Event`` is required; a signed body without one is not from GitHub."""
    body = json.dumps({"action": "opened"}).encode("utf-8")
    headers = {
        "X-GitHub-Delivery": "no-event-1",
        "X-Hub-Signature-256": stub_github.sign(body),
        "Content-Type": "application/json",
    }

    response = client.post(WEBHOOK_URL, content=body, headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == STATUS_INVALID
    assert _jobs(route_session) == []
