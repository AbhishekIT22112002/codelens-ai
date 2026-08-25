"""``POST /webhooks/github`` — the unauthenticated, signature-verified front door.

Everything CodeLens does to a pull request starts here, which makes this the highest-risk
endpoint in the product. Five properties are load-bearing:

**1. The signature is checked against the raw bytes, before anything is parsed.**
:func:`~app.services.github.webhook.verify_signature` HMAC-SHA256s the body exactly as it
arrived and compares with :func:`hmac.compare_digest`. It is never given a re-serialised
body: ``json.dumps(json.loads(body))`` differs from the original in key order, separator
whitespace and unicode escaping, so verifying against it fails for honest requests and,
worse, invites someone to "fix" it by weakening the check. Nothing downstream — not the
JSON decode, not a single database read — happens until verification passes.

**2. Verification fails closed.** With ``GITHUB_WEBHOOK_SECRET`` unset,
``verify_signature`` returns ``False`` and *every* delivery is rejected with 401. An
unauthenticated webhook endpoint would let anyone make CodeLens clone and analyse
arbitrary repositories on someone else's tenant. ``docs/github-app.md`` section 8
documents the 401 as the expected symptom of a missing or mismatched secret.

**3. Deliveries are idempotent on ``X-GitHub-Delivery``.** GitHub's guarantee is *at
least* once: it redelivers on timeouts and ``pull_request.synchronize`` fires on every
push. The delivery id is recorded with a unique constraint and a repeat returns the
recorded outcome without re-processing (ADR-0007). Below that, the analysis job itself is
keyed on ``(job_type, repository, head sha, base sha)``, so even a *new* delivery
describing already-analysed code collapses onto the existing job. Double-analysing a pull
request is both a duplicate-comment bug and an LLM cost leak.

**4. Nothing expensive runs inline.** GitHub times out at 10 seconds. This endpoint
verifies, persists, commits and enqueues; the analysis happens in Celery.

**5. Unknown events are acknowledged, not rejected.** A subscription CodeLens does not
handle yet returns 200 with ``status="ignored"``. Erroring instead would rack up
consecutive failures on the App's webhook and eventually get it disabled — breaking the
events that *do* work.

The commit-then-dispatch ordering is mandatory and is enforced by structure below: Redis
is faster than a PostgreSQL commit, so a task enqueued before the commit can start, fail
to find its own job row, and leave a job queued forever.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Final

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.db import session_scope
from app.core.errors import AuthError, ValidationError
from app.core.logging import get_logger
from app.models.enums import JobType
from app.repositories.webhook_event import WebhookEventRepo
from app.schemas.github import WebhookAck
from app.services.github.webhook import (
    DELIVERY_HEADER,
    EVENT_HEADER,
    HANDLED_EVENTS,
    SIGNATURE_HEADER,
    handle_event,
    parse_event,
    requires_installation_sync,
    verify_signature,
)

__all__ = ["router"]

logger = get_logger(__name__)

router = APIRouter()

#: ``WebhookAck.status`` values this endpoint can return.
#:
#: ``queued``     the delivery produced an analysis job, and it has been dispatched
#: ``accepted``   handled, but there was nothing to run (draft PR, closed PR, ping,
#:                analysis disabled, a commit already analysed, an installation event)
#: ``duplicate``  this ``X-GitHub-Delivery`` was already recorded; nothing re-ran
#: ``ignored``    the event type has no handler; recorded for audit and dropped
#: ``invalid``    signed by GitHub but unusable (unparseable body, no delivery id)
STATUS_QUEUED: Final[str] = "queued"
STATUS_ACCEPTED: Final[str] = "accepted"
STATUS_DUPLICATE: Final[str] = "duplicate"
STATUS_IGNORED: Final[str] = "ignored"
STATUS_INVALID: Final[str] = "invalid"


@router.post(
    "/webhooks/github",
    response_model=WebhookAck,
    summary="Receive a GitHub webhook delivery",
    responses={
        200: {"description": "Delivery verified and recorded. See `status` for what happened."},
        401: {"description": "Signature missing, malformed, or not matching the raw body."},
    },
)
async def github_webhook(request: Request) -> WebhookAck:
    """Verify, record and enqueue one GitHub webhook delivery.

    Requires: **no bearer token.** GitHub cannot present one. Authentication is the
    ``X-Hub-Signature-256`` HMAC over the raw body, which is strictly stronger here: it
    proves the payload was produced by someone holding the App's webhook secret and that
    not one byte of it has been altered.

    Handled events (``app.services.github.webhook.HANDLED_EVENTS``): ``ping``,
    ``installation``, ``installation_repositories``, ``pull_request``
    (``opened`` / ``synchronize`` / ``reopened`` / ``ready_for_review`` queue an
    analysis; ``closed`` updates state only), and ``push`` to the default branch, which
    refreshes the baseline index that pull-request analysis diffs against. Anything else
    — ``check_suite`` included, which the service layer does not implement — is recorded
    for audit and acknowledged with ``status="ignored"``.

    **Why ``async def`` when the work below is synchronous SQLAlchemy.** The raw body is
    only reachable through ``await request.body()``; a plain ``def`` endpoint would have
    to let FastAPI parse the body into a model first, and the signature must be verified
    against the bytes GitHub actually signed, not a re-serialisation of them. So the
    endpoint is ``async def`` — and it holds **no** ``Session``, as build-contract
    section 0 requires. The blocking database work is handed to
    :func:`~fastapi.concurrency.run_in_threadpool`, which is exactly what Starlette would
    do for a ``def`` endpoint, so the event loop is never blocked by the upserts.

    Args:
        request: The in-flight request; the raw body and the ``X-Hub-*`` /
            ``X-GitHub-*`` headers are read directly from it.

    Returns:
        A :class:`~app.schemas.github.WebhookAck` naming the outcome and, when one was
        created, the analysis job id. Always 200 once the signature verifies — even for
        events that do nothing.

    Raises:
        AuthError: 401 ``invalid_signature`` — the signature is absent, malformed, or
            does not match. The same answer covers "no secret is configured", because
            verification fails closed.
    """
    # Read the exact bytes GitHub signed. Do not touch the body any other way.
    raw_body = await request.body()

    if not _verify(raw_body, request.headers.get(SIGNATURE_HEADER)):
        logger.warning(
            "webhook_rejected_signature",
            event_type=request.headers.get(EVENT_HEADER),
            delivery_id=request.headers.get(DELIVERY_HEADER),
            secret_configured=bool(settings.github_webhook_secret),
        )
        raise AuthError(
            "Webhook signature verification failed.",
            code="invalid_signature",
        )

    # Verified. Everything below is synchronous database work, so it runs off the loop.
    return await run_in_threadpool(_process_delivery, dict(request.headers), raw_body)


def _verify(raw_body: bytes, signature_header: str | None) -> bool:
    """Verify the delivery signature against the raw body.

    A one-line wrapper so the endpoint reads as a single decision and the secret is
    sourced in exactly one place. :func:`~app.services.github.webhook.verify_signature`
    is constant-time, never raises, and returns ``False`` when no secret is configured.

    Args:
        raw_body: The bytes exactly as received.
        signature_header: The ``X-Hub-Signature-256`` value, or ``None``.

    Returns:
        ``True`` only when the signature is present, well formed and correct.
    """
    return verify_signature(settings.github_webhook_secret, raw_body, signature_header)


def _process_delivery(headers: Mapping[str, str], raw_body: bytes) -> WebhookAck:
    """Parse, de-duplicate, apply and enqueue one verified delivery.

    Runs in a worker thread. It owns its own transaction through
    :func:`~app.core.db.session_scope` rather than taking the request-scoped ``get_db``
    session, for two reasons: the ``async def`` endpoint must not hold a ``Session``, and
    the delivery has to be **committed before** any Celery task is dispatched. The
    dispatches therefore sit *outside* the ``with`` block — that indentation is the
    ordering guarantee, not a style choice.

    If the handler raises, ``session_scope`` rolls back. The delivery row disappears with
    it, so GitHub's redelivery reprocesses the event cleanly rather than hitting the
    idempotency check and silently doing nothing.

    Args:
        headers: The request headers (already lower-cased by Starlette).
        raw_body: The verified raw body.

    Returns:
        The acknowledgement to return to GitHub.
    """
    try:
        event = parse_event(headers, raw_body)
    except ValidationError as exc:
        # Correctly signed but unusable. Retrying cannot help, and a 4xx would count
        # against the App's webhook health, so acknowledge and shout in the logs instead.
        logger.error("webhook_payload_unusable", code=exc.code, error=exc.message)
        return WebhookAck(
            status=STATUS_INVALID,
            event=str(headers.get(EVENT_HEADER) or "") or None,
            delivery_id=str(headers.get(DELIVERY_HEADER) or "") or None,
            detail=exc.message,
        )

    if not event.delivery_id:
        # Without a delivery id there is no idempotency key, so processing this could
        # duplicate work on every redelivery. Refuse rather than guess.
        logger.warning("webhook_delivery_id_missing", event_type=event.event_type)
        return WebhookAck(
            status=STATUS_INVALID,
            event=event.event_type,
            detail="Missing X-GitHub-Delivery header; the delivery cannot be de-duplicated.",
        )

    job_id: uuid.UUID | None = None
    job_type: JobType | None = None

    with session_scope() as db:
        recorded = WebhookEventRepo(db).get_by_delivery_id(event.delivery_id)
        if recorded is not None:
            logger.info(
                "webhook_delivery_replayed",
                delivery_id=event.delivery_id,
                event_type=event.event_type,
                action=event.action,
                processed=recorded.processed,
            )
            return WebhookAck(
                status=STATUS_DUPLICATE,
                event=event.event_type,
                delivery_id=event.delivery_id,
                detail=(
                    "Delivery already processed."
                    if recorded.processed
                    else "Delivery already recorded; a previous attempt failed and was logged."
                ),
            )

        job = handle_event(db, event)
        if job is not None:
            job_id = job.id
            job_type = job.job_type
    # The transaction is committed here. Only now may anything be enqueued.

    if job_id is not None and job_type is not None:
        _dispatch_job(job_id, job_type)

    if requires_installation_sync(event) and event.installation_id:
        _dispatch_installation_sync(event.installation_id)

    return _acknowledge(event.event_type, event.action, event.delivery_id, job_id)


def _acknowledge(
    event_type: str,
    action: str | None,
    delivery_id: str,
    job_id: uuid.UUID | None,
) -> WebhookAck:
    """Describe what a freshly processed delivery actually did.

    Args:
        event_type: The ``X-GitHub-Event`` value.
        action: The payload's ``action``, when it had one.
        delivery_id: GitHub's delivery id.
        job_id: The job that was dispatched, when one was.

    Returns:
        The acknowledgement, distinguishing "queued work" from "handled, nothing to do"
        from "no handler for this event type".
    """
    if job_id is not None:
        outcome, detail = STATUS_QUEUED, "Analysis queued."
    elif event_type not in HANDLED_EVENTS:
        outcome, detail = STATUS_IGNORED, f"No handler for {event_type!r}; recorded for audit."
    else:
        outcome, detail = STATUS_ACCEPTED, "Delivery handled; no analysis was required."

    logger.info(
        "webhook_acknowledged",
        delivery_id=delivery_id,
        event_type=event_type,
        action=action,
        status=outcome,
        job_id=str(job_id) if job_id else None,
    )
    return WebhookAck(
        status=outcome,
        job_id=job_id,
        event=event_type,
        delivery_id=delivery_id,
        detail=detail,
    )


def _dispatch_job(job_id: uuid.UUID, job_type: JobType) -> None:
    """Enqueue the analysis task for a committed job, surviving a broker outage.

    A failure to reach the broker must not fail the webhook: the job row is already
    durable, and ``codelens.reap_stale_jobs`` sweeps up jobs that never started. Losing
    the *row* by returning an error to GitHub would be far worse than losing the
    dispatch, because GitHub's redelivery would then hit the idempotency check.

    Args:
        job_id: The committed job.
        job_type: Which pipeline to run.
    """
    from app.workers.tasks import dispatch_job_id

    try:
        dispatch_job_id(job_id, job_type)
    except Exception as exc:  # noqa: BLE001 - the job row is durable; never fail the ack
        logger.error(
            "webhook_dispatch_failed",
            job_id=str(job_id),
            job_type=job_type.value,
            error_type=type(exc).__name__,
        )


def _dispatch_installation_sync(installation_id: int) -> None:
    """Enqueue a repository refresh after an installation event.

    Installation payloads describe repositories sparsely — an id, a name and a private
    flag, with no default branch or clone URL — so the handler records what it can and
    ``codelens.sync_installation`` fetches the real objects. Like :func:`_dispatch_job`,
    a broker failure is logged rather than raised.

    Args:
        installation_id: GitHub's numeric installation id.
    """
    from app.workers.tasks import sync_installation

    try:
        sync_installation.delay(str(installation_id))
    except Exception as exc:  # noqa: BLE001 - the installation row is durable
        logger.error(
            "webhook_installation_sync_dispatch_failed",
            installation_id=installation_id,
            error_type=type(exc).__name__,
        )
