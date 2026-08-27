"""GitHub webhook verification, parsing and dispatch.

This module is the front door of the whole product: everything CodeLens does to a pull
request starts with one of these deliveries.

**Signature verification fails closed.** :func:`verify_signature` is constant-time, never
raises, and returns ``False`` when no secret is configured — an unset
``GITHUB_WEBHOOK_SECRET`` rejects every delivery rather than trusting all of them.

**Effectively-once processing.** GitHub's delivery guarantee is *at least* once: it
redelivers on timeouts, and ``pull_request.synchronize`` fires on every push. So
:func:`handle_event` records the ``X-GitHub-Delivery`` id first and returns immediately if
that id was already recorded (ADR-0007). Below that, the analysis job itself is keyed on
``(job_type, repository, head sha, base sha)``, so even a *new* delivery describing code
that was already analysed collapses onto the existing job.

**Transaction ordering — the important rule.**
:func:`handle_event` **never dispatches a Celery task.** It returns the
:class:`~app.models.analysis_job.AnalysisJob` row and lets the HTTP layer commit *first*
and dispatch *after*. The reason is a real race: Redis is faster than PostgreSQL's commit,
so a task dispatched before the commit can start, look for its job row, and not find it —
producing a job that is queued forever and a webhook that appears to have done nothing.
The endpoint therefore looks like::

    job = handle_event(db, event)
    db.commit()  # the row is now durable
    if job is not None:
        analyze_pull_request.delay(str(job.id))

The same rule applies to installation syncing. :func:`handle_event` returns ``None`` for
installation events (there is no analysis job to run); use
:func:`requires_installation_sync` to decide whether to dispatch
``codelens.sync_installation`` after the commit.

**Tenant isolation.** A repository is only ever attached to the organization that owns the
*installation* named in the delivery. If no installation row is known, the delivery is
logged and dropped — CodeLens never guesses which tenant a repository belongs to
(ADR-0014).
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from app.core.errors import ValidationError
from app.core.logging import get_logger
from app.models.enums import JobType
from app.repositories.installation import InstallationRepo, as_mapping
from app.repositories.pull_request import PullRequestRepo
from app.repositories.repository import RepositoryRepo
from app.repositories.webhook_event import WebhookEventRepo
from app.services.github.client import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.analysis_job import AnalysisJob
    from app.models.github_installation import GitHubInstallation
    from app.models.repository import Repository

__all__ = [
    "DELIVERY_HEADER",
    "EVENT_HEADER",
    "HANDLED_EVENTS",
    "PR_ANALYSIS_ACTIONS",
    "SIGNATURE_HEADER",
    "SYNC_TRIGGERING_EVENTS",
    "WebhookEvent",
    "handle_event",
    "parse_event",
    "requires_installation_sync",
    "verify_signature",
]

logger = get_logger(__name__)

#: Header carrying the HMAC-SHA256 signature of the raw body.
SIGNATURE_HEADER: Final[str] = "x-hub-signature-256"

#: Header carrying GitHub's unique delivery id — the idempotency key.
DELIVERY_HEADER: Final[str] = "x-github-delivery"

#: Header carrying the event name (``pull_request``, ``push``, ...).
EVENT_HEADER: Final[str] = "x-github-event"

#: Prefix of the value in :data:`SIGNATURE_HEADER`.
SIGNATURE_PREFIX: Final[str] = "sha256="

#: Pull-request actions that mean "there is new code to analyse". ``ready_for_review`` is
#: included because that is the moment a draft becomes reviewable.
PR_ANALYSIS_ACTIONS: Final[frozenset[str]] = frozenset(
    {"opened", "synchronize", "reopened", "ready_for_review"}
)

#: Installation actions that (re)write the installation row itself.
INSTALLATION_UPSERT_ACTIONS: Final[frozenset[str]] = frozenset(
    {"created", "new_permissions_accepted"}
)

#: Events after which the caller should dispatch ``codelens.sync_installation`` to fetch
#: full repository objects — webhook payloads describe repositories only sparsely.
SYNC_TRIGGERING_EVENTS: Final[frozenset[str]] = frozenset(
    {"installation", "installation_repositories"}
)

#: The all-zero sha git uses for "this ref did not exist" / "this ref was deleted".
EMPTY_SHA: Final[str] = "0" * 40

#: Keys copied from an existing repository row into a sparse webhook payload.
_SPARSE_REPOSITORY_KEYS: Final[tuple[tuple[str, str], ...]] = (
    ("default_branch", "default_branch"),
    ("clone_url", "clone_url"),
    ("html_url", "html_url"),
    ("language", "primary_language"),
)

#: Truthy strings accepted for the per-repository ``analyze_drafts`` setting.
_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True, slots=True)
class WebhookEvent:
    """One verified GitHub webhook delivery, normalised.

    Attributes:
        delivery_id: GitHub's ``X-GitHub-Delivery`` id — unique per delivery attempt
            group and the idempotency key for the whole pipeline.
        event_type: The ``X-GitHub-Event`` value, e.g. ``"pull_request"``.
        action: The payload's ``action``, e.g. ``"synchronize"``. ``None`` for events
            such as ``push`` that have none.
        installation_id: GitHub's numeric installation id, when the delivery names one.
        payload: The decoded JSON body, verbatim.
        repository_full_name: ``"owner/name"``, when the delivery names a repository.

    """

    delivery_id: str
    event_type: str
    action: str | None = None
    installation_id: int | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    repository_full_name: str | None = None

    def __repr__(self) -> str:
        """Return a representation that omits the (potentially large) payload."""
        return (
            f"WebhookEvent(delivery_id={self.delivery_id!r}, event_type={self.event_type!r}, "
            f"action={self.action!r}, installation_id={self.installation_id!r}, "
            f"repository_full_name={self.repository_full_name!r})"
        )


# --------------------------------------------------------------- verification --


def verify_signature(secret: str, body: bytes, signature_header: str | None) -> bool:
    """Verify GitHub's ``X-Hub-Signature-256`` header against the raw request body.

    The comparison uses :func:`hmac.compare_digest`, so it leaks no timing information
    about how much of a forged signature was correct. The function never raises: a
    malformed header, a non-hex digest or a missing secret are all simply "not verified".

    Args:
        secret: The shared secret configured on the GitHub App
            (``settings.github_webhook_secret``).
        body: The **raw** request body, exactly as received. Re-serialising the parsed
            JSON changes the bytes and always fails verification.
        signature_header: The header value, of the form ``sha256=<hex digest>``.

    Returns:
        ``True`` only when the signature is present, well-formed and correct.

    """
    if not secret:
        # Fail closed: without a secret every payload is unauthenticated, and an
        # unauthenticated webhook can make CodeLens analyse arbitrary repositories.
        logger.error("webhook_secret_not_configured")
        return False
    if not signature_header:
        logger.warning("webhook_signature_missing")
        return False
    try:
        header = str(signature_header).strip()
        if not header.lower().startswith(SIGNATURE_PREFIX):
            logger.warning("webhook_signature_malformed")
            return False
        provided = header[len(SIGNATURE_PREFIX) :].strip().lower()
        if len(provided) != 64:
            logger.warning("webhook_signature_malformed")
            return False
        expected = hmac.new(
            secret.encode("utf-8"),
            body or b"",
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(expected, provided):
            return True
        logger.warning("webhook_signature_mismatch")
        return False
    except Exception as exc:  # noqa: BLE001 - verification must never raise
        logger.warning("webhook_signature_error", error_type=type(exc).__name__)
        return False


def parse_event(headers: Mapping[str, str], body: bytes) -> WebhookEvent:
    """Normalise a verified delivery into a :class:`WebhookEvent`.

    Header lookup is case-insensitive, so a plain ``dict`` works as well as Starlette's
    ``Headers``.

    Args:
        headers: Request headers.
        body: The raw request body, already signature-verified.

    Returns:
        The parsed event.

    Raises:
        ValidationError: When the body is not a JSON object, or the ``X-GitHub-Event``
            header is missing. Both mean the request did not come from GitHub's webhook
            machinery, however well it was signed.

    """
    lookup = {str(key).lower(): value for key, value in headers.items()}
    event_type = str(lookup.get(EVENT_HEADER) or "").strip()
    if not event_type:
        raise ValidationError(
            "Missing X-GitHub-Event header.",
            code="webhook_event_missing",
        )
    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(
            "Webhook body is not valid JSON.",
            code="webhook_payload_invalid",
        ) from exc
    if not isinstance(payload, dict):
        raise ValidationError(
            "Webhook body is not a JSON object.",
            code="webhook_payload_invalid",
        )

    installation = as_mapping(payload.get("installation"))
    repository = as_mapping(payload.get("repository"))
    action = payload.get("action")
    return WebhookEvent(
        delivery_id=str(lookup.get(DELIVERY_HEADER) or "").strip(),
        event_type=event_type,
        action=str(action).strip() if action else None,
        installation_id=_optional_int(installation.get("id")),
        payload=payload,
        repository_full_name=str(repository.get("full_name") or "") or None,
    )


def requires_installation_sync(event: WebhookEvent) -> bool:
    """Return ``True`` when this delivery should be followed by a repository sync.

    Installation payloads describe repositories sparsely — an id, a name and a private
    flag, with no default branch or clone URL. :func:`handle_event` records what it can and
    leaves the full refresh to ``codelens.sync_installation``, which the caller should
    dispatch *after* committing.

    Args:
        event: The parsed delivery.

    Returns:
        ``True`` for installation and installation-repositories events.

    """
    return event.event_type in SYNC_TRIGGERING_EVENTS


# ------------------------------------------------------------------- dispatch --


def handle_event(db: Session, event: WebhookEvent) -> AnalysisJob | None:
    """Record a delivery and apply it, returning any job that now needs dispatching.

    Nothing here commits and nothing here talks to Celery — see the module docstring for
    the ordering rule that makes this safe.

    Args:
        db: An open session owned by the caller.
        event: The parsed, signature-verified delivery.

    Returns:
        The :class:`~app.models.analysis_job.AnalysisJob` the caller should dispatch after
        committing, or ``None`` when there is nothing to run. ``None`` covers all the
        ordinary cases: a redelivered id, a draft pull request, an event CodeLens does not
        act on, a repository with analysis disabled, and a commit whose analysis already
        finished.

    Raises:
        Exception: Anything a handler raises is re-raised after being recorded on the
            delivery row. If the caller then rolls back, the delivery row disappears with
            it and GitHub's redelivery reprocesses the event cleanly; if the caller
            commits, the row keeps ``processing_error`` for triage.

    """
    events = WebhookEventRepo(db)
    if not event.delivery_id:
        # Without a delivery id there is no idempotency key, so processing it could
        # duplicate work on every redelivery. Refuse rather than guess.
        logger.warning("webhook_delivery_id_missing", event_type=event.event_type)
        return None

    record, created = events.record(
        event.delivery_id,
        event.event_type,
        event.action,
        event.payload,
        installation_id=event.installation_id,
        repository_full_name=event.repository_full_name,
    )
    if not created:
        logger.info(
            "webhook_delivery_already_processed",
            delivery_id=event.delivery_id,
            event_type=event.event_type,
            action=event.action,
        )
        return None

    handler = _HANDLERS.get(event.event_type)
    if handler is None:
        logger.info(
            "webhook_event_not_handled",
            event_type=event.event_type,
            action=event.action,
        )
        events.mark_processed(record)
        return None

    try:
        job = handler(db, event)
    except Exception as exc:
        logger.error(
            "webhook_handling_failed",
            delivery_id=event.delivery_id,
            event_type=event.event_type,
            action=event.action,
            error=redact_secrets(str(exc)),
            error_type=type(exc).__name__,
        )
        events.mark_processed(record, error=exc)
        raise

    events.mark_processed(record)
    return job


# ------------------------------------------------------------------- handlers --


def _handle_ping(db: Session, event: WebhookEvent) -> AnalysisJob | None:
    """Acknowledge the ``ping`` GitHub sends when a webhook is first configured."""
    logger.info("webhook_ping", hook_id=_optional_int(event.payload.get("hook_id")))
    return None


def _handle_installation(db: Session, event: WebhookEvent) -> AnalysisJob | None:
    """Apply an ``installation`` event: install, uninstall, suspend, unsuspend."""
    action = event.action or ""
    installations = InstallationRepo(db)

    if action in INSTALLATION_UPSERT_ACTIONS:
        # create_organization=False: a webhook may refresh an installation it already
        # knows, but it may not decide which tenant a NEW one belongs to. It has no
        # signed state, so the only answer it could give is one guessed from the GitHub
        # account -- and because GitHub delivers this event before redirecting the
        # browser, that guess would win the race against the truth.
        installation, created = installations.upsert_from_webhook(
            event.payload,
            create_organization=False,
        )
        if installation is None:
            logger.info(
                "webhook_installation_deferred",
                action=action,
                reason="no_tenant_yet",
                detail="waiting for the install callback, which carries a signed tenant",
            )
            return None
        logger.info(
            "webhook_installation_upserted",
            installation_id=installation.installation_id,
            organization_id=str(installation.organization_id),
            account_login=installation.account_login,
            created=created,
            action=action,
        )
        # Repository objects in this payload are sparse, so the full set is fetched by
        # ``codelens.sync_installation`` — see ``requires_installation_sync``.
        return None

    known = _lookup_installation(installations, event)
    if known is None:
        return None

    if action == "deleted":
        installations.mark_deleted(known)
        deactivated = _deactivate_installation_repositories(db, known)
        logger.info(
            "webhook_installation_deleted",
            installation_id=known.installation_id,
            repositories_deactivated=deactivated,
        )
    elif action == "suspend":
        installations.mark_suspended(known, suspended=True)
        logger.info("webhook_installation_suspended", installation_id=known.installation_id)
    elif action == "unsuspend":
        installations.mark_suspended(known, suspended=False)
        logger.info(
            "webhook_installation_unsuspended",
            installation_id=known.installation_id,
        )
    else:
        logger.info("webhook_installation_action_ignored", action=action)
    return None


def _handle_installation_repositories(db: Session, event: WebhookEvent) -> AnalysisJob | None:
    """Apply repositories being added to, or removed from, an installation."""
    installations = InstallationRepo(db)
    installation = _lookup_installation(installations, event)
    if installation is None:
        return None

    repositories = RepositoryRepo(db)
    organization_id = installation.organization_id
    added = 0
    removed = 0

    for item in _object_list(event.payload.get("repositories_added")):
        existing = _existing_repository(repositories, organization_id, item)
        repositories.upsert_from_github(
            organization_id,
            installation,
            _enrich_repository_payload(item, existing),
        )
        added += 1

    for item in _object_list(event.payload.get("repositories_removed")):
        existing = _existing_repository(repositories, organization_id, item)
        if existing is not None:
            repositories.set_active(existing, is_active=False)
            removed += 1

    logger.info(
        "webhook_installation_repositories",
        installation_id=installation.installation_id,
        action=event.action,
        added=added,
        removed=removed,
    )
    return None


def _handle_pull_request(db: Session, event: WebhookEvent) -> AnalysisJob | None:
    """Mirror a pull request and, when there is new code, queue its analysis."""
    action = event.action or ""
    installations = InstallationRepo(db)
    installation = _lookup_installation(installations, event, require_active=True)
    if installation is None:
        return None

    repository = _upsert_repository(db, installation, event)
    if repository is None:
        return None

    pull_requests = PullRequestRepo(db)
    pull_request, _ = pull_requests.upsert_from_webhook(repository, event.payload)

    if action == "closed":
        # ``upsert_from_webhook`` already derived MERGED vs CLOSED from ``state`` +
        # ``merged``, which is the whole of "mark status" for a closed PR.
        logger.info(
            "webhook_pull_request_closed",
            repository=repository.full_name,
            number=pull_request.number,
            status=pull_request.status.value,
        )
        return None

    if action not in PR_ANALYSIS_ACTIONS:
        logger.info(
            "webhook_pull_request_action_ignored",
            repository=repository.full_name,
            number=pull_request.number,
            action=action,
        )
        return None

    if not repository.is_active or not repository.analysis_enabled:
        logger.info(
            "webhook_pull_request_analysis_disabled",
            repository=repository.full_name,
            number=pull_request.number,
            is_active=repository.is_active,
            analysis_enabled=repository.analysis_enabled,
        )
        return None

    if pull_request.is_draft and not _analyze_drafts(repository):
        logger.info(
            "webhook_pull_request_draft_skipped",
            repository=repository.full_name,
            number=pull_request.number,
        )
        return None

    if not pull_request.head_sha:
        logger.warning(
            "webhook_pull_request_missing_head_sha",
            repository=repository.full_name,
            number=pull_request.number,
        )
        return None

    return _queue_job(
        db,
        repository=repository,
        job_type=JobType.PULL_REQUEST_ANALYSIS,
        commit_sha=pull_request.head_sha,
        base_sha=pull_request.base_sha or None,
        pull_request_id=pull_request.id,
        context={"number": pull_request.number, "action": action},
    )


def _handle_push(db: Session, event: WebhookEvent) -> AnalysisJob | None:
    """Refresh the default-branch baseline index after a push to it.

    Pull-request analysis is incremental against that baseline (ADR-0016), so the baseline
    has to keep up with the branch PRs are opened against. Pushes to any other ref are
    ignored: the PR events already cover them.
    """
    payload = event.payload
    if payload.get("deleted"):
        return None

    installations = InstallationRepo(db)
    installation = _lookup_installation(installations, event, require_active=True)
    if installation is None:
        return None

    repository = _upsert_repository(db, installation, event)
    if repository is None:
        return None

    ref = str(payload.get("ref") or "")
    expected_ref = f"refs/heads/{repository.default_branch}"
    if ref != expected_ref:
        logger.info(
            "webhook_push_ref_ignored",
            repository=repository.full_name,
            ref=ref,
            default_branch=repository.default_branch,
        )
        return None

    head_sha = str(payload.get("after") or "").strip()
    if not head_sha or head_sha == EMPTY_SHA:
        return None

    if not repository.is_active or not repository.analysis_enabled:
        logger.info(
            "webhook_push_analysis_disabled",
            repository=repository.full_name,
            is_active=repository.is_active,
            analysis_enabled=repository.analysis_enabled,
        )
        return None

    if repository.last_indexed_sha == head_sha:
        logger.info(
            "webhook_push_already_indexed",
            repository=repository.full_name,
            commit_sha=head_sha,
        )
        return None

    return _queue_job(
        db,
        repository=repository,
        job_type=JobType.REPOSITORY_INDEX,
        commit_sha=head_sha,
        base_sha=None,
        pull_request_id=None,
        context={"ref": ref},
    )


#: Event name -> handler. Anything absent is recorded and ignored, which is what keeps a
#: newly-subscribed event from breaking the endpoint.
_HANDLERS: Final[dict[str, Callable[[Session, WebhookEvent], AnalysisJob | None]]] = {
    "ping": _handle_ping,
    "installation": _handle_installation,
    "installation_repositories": _handle_installation_repositories,
    "pull_request": _handle_pull_request,
    "push": _handle_push,
}

#: Events this module acts on. Everything else is recorded for audit and ignored.
HANDLED_EVENTS: Final[frozenset[str]] = frozenset(_HANDLERS)


# -------------------------------------------------------------------- helpers --


def _queue_job(
    db: Session,
    *,
    repository: Repository,
    job_type: JobType,
    commit_sha: str,
    base_sha: str | None,
    pull_request_id: Any,
    context: Mapping[str, Any],
) -> AnalysisJob | None:
    """Create (or find) the job for this commit and decide whether to dispatch it.

    ``get_or_create_job`` is imported lazily: ``app.workers`` imports the services layer,
    so a module-level import here would close the cycle, and a webhook handler must not
    drag Celery's task registry into the API process at import time.

    Returns:
        The job when the caller should dispatch it — either it was just created, or an
        existing job is still short of a terminal state and may have lost its dispatch.
        ``None`` when an identical analysis already finished, so re-running it would only
        spend LLM budget to post the same comments again (ADR-0007).

    """
    from app.workers.idempotency import get_or_create_job

    job, created = get_or_create_job(
        db,
        repository_id=repository.id,
        job_type=job_type,
        commit_sha=commit_sha,
        base_sha=base_sha,
        pull_request_id=pull_request_id,
    )
    if not created and bool(job.is_terminal):
        logger.info(
            "webhook_job_already_complete",
            repository=repository.full_name,
            job_id=str(job.id),
            job_type=job.job_type.value,
            status=job.status.value,
            commit_sha=commit_sha,
            **dict(context),
        )
        return None

    logger.info(
        "webhook_job_queued",
        repository=repository.full_name,
        job_id=str(job.id),
        job_type=job.job_type.value,
        commit_sha=commit_sha,
        created=created,
        **dict(context),
    )
    return job


def _lookup_installation(
    installations: InstallationRepo,
    event: WebhookEvent,
    *,
    require_active: bool = False,
) -> GitHubInstallation | None:
    """Resolve the installation a delivery belongs to, or log why it cannot be used.

    Returning ``None`` is how tenant isolation is enforced on the webhook path: without a
    known installation there is no organization to attach a repository to, and guessing
    one would mean writing a customer's code into somebody else's tenant (ADR-0014).

    Args:
        installations: The installation data-access repository.
        event: The parsed delivery.
        require_active: When ``True``, also reject a suspended or uninstalled
            installation — analysis would fail at the first API call anyway.

    Returns:
        The installation, or ``None``.

    """
    if not event.installation_id:
        logger.warning(
            "webhook_installation_id_missing",
            event_type=event.event_type,
            action=event.action,
            repository=event.repository_full_name,
        )
        return None
    installation = installations.get_by_installation_id(event.installation_id)
    if installation is None:
        logger.warning(
            "webhook_installation_unknown",
            installation_id=event.installation_id,
            event_type=event.event_type,
            repository=event.repository_full_name,
        )
        return None
    if require_active and installation.deleted_at is not None:
        logger.info(
            "webhook_installation_deleted_skip",
            installation_id=installation.installation_id,
            event_type=event.event_type,
        )
        return None
    if require_active and installation.suspended_at is not None:
        logger.info(
            "webhook_installation_suspended_skip",
            installation_id=installation.installation_id,
            event_type=event.event_type,
        )
        return None
    return installation


def _upsert_repository(
    db: Session,
    installation: GitHubInstallation,
    event: WebhookEvent,
) -> Repository | None:
    """Create or refresh the repository named by a delivery."""
    block = as_mapping(event.payload.get("repository"))
    if not block:
        logger.warning(
            "webhook_repository_missing",
            event_type=event.event_type,
            action=event.action,
        )
        return None
    repositories = RepositoryRepo(db)
    existing = _existing_repository(repositories, installation.organization_id, block)
    repository, _ = repositories.upsert_from_github(
        installation.organization_id,
        installation,
        _enrich_repository_payload(block, existing),
    )
    return repository


def _existing_repository(
    repositories: RepositoryRepo,
    organization_id: Any,
    payload: Mapping[str, Any],
) -> Repository | None:
    """Find the row a payload refers to, by GitHub id and then by full name."""
    github_repo_id = _optional_int(payload.get("id"))
    if github_repo_id:
        found = repositories.get_by_github_id(organization_id, github_repo_id)
        if found is not None:
            return found
    full_name = str(payload.get("full_name") or "").strip()
    return repositories.get_by_full_name(organization_id, full_name) if full_name else None


def _enrich_repository_payload(
    payload: Mapping[str, Any],
    existing: Repository | None,
) -> dict[str, Any]:
    """Fill a sparse webhook repository object from the row we already have.

    ``installation`` and ``installation_repositories`` payloads carry only ``id``,
    ``name``, ``full_name`` and ``private``. Passing that straight to
    :meth:`~app.repositories.repository.RepositoryRepo.upsert_from_github` would reset
    ``default_branch`` to ``"main"`` on a repository whose default branch is ``master``,
    and the push handler compares against ``default_branch`` — the baseline index would
    silently stop refreshing. So the missing keys are copied from the existing row, and
    only a full payload (pull-request and push events) is allowed to change them.

    Args:
        payload: The webhook's repository object.
        existing: The row already stored for it, if any.

    Returns:
        A copy of ``payload`` with any missing keys filled in.

    """
    enriched = dict(payload)
    if existing is None:
        return enriched
    for payload_key, column in _SPARSE_REPOSITORY_KEYS:
        if not enriched.get(payload_key):
            value = getattr(existing, column, None)
            if value:
                enriched[payload_key] = value
    return enriched


def _deactivate_installation_repositories(
    db: Session,
    installation: GitHubInstallation,
) -> int:
    """Deactivate every repository an uninstalled installation used to cover.

    The rows are kept, not deleted: past analyses stay readable, and re-installing simply
    reactivates them.

    Returns:
        How many repositories were deactivated.

    """
    repositories = RepositoryRepo(db)
    rows = repositories.list(
        filters={
            "organization_id": installation.organization_id,
            "installation_id": installation.id,
            "is_active": True,
        }
    )
    for row in rows:
        repositories.set_active(row, is_active=False)
    return len(rows)


def _analyze_drafts(repository: Repository) -> bool:
    """Return ``True`` when this repository opted into analysing draft pull requests."""
    value = (repository.settings or {}).get("analyze_drafts", False)
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return bool(value)


def _object_list(value: Any) -> list[Mapping[str, Any]]:
    """Return the mappings in a payload list, ignoring anything else."""
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def _optional_int(value: Any) -> int | None:
    """Parse a positive int, returning ``None`` for anything else."""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None
