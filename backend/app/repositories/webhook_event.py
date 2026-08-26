"""Data access for :class:`~app.models.webhook_event.WebhookEvent`.

``POST /webhooks/github`` verifies the HMAC signature, writes the delivery here,
and returns immediately; all real work happens in Celery.  The unique constraint
on ``delivery_id`` (GitHub's ``X-GitHub-Delivery`` header) is what makes
redelivery a no-op, and keeping the full ``payload`` means a bug in event
handling can be replayed without asking GitHub to resend.

Note:
    The stored payload is the raw GitHub body, kept verbatim for replay
    fidelity.  It must never be written to a log line -- log ``delivery_id``,
    ``event_type`` and ``action`` instead, as this module does.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, select
from sqlalchemy.exc import IntegrityError

from app.core.logging import get_logger
from app.models.webhook_event import WebhookEvent
from app.repositories.base import BaseRepo, redact_error

__all__ = ["WebhookEventRepo"]

logger = get_logger(__name__)


class WebhookEventRepo(BaseRepo[WebhookEvent]):
    """Data access for the GitHub webhook delivery audit log."""

    model = WebhookEvent

    # ------------------------------------------------------------------ reads --

    def get_by_delivery_id(self, delivery_id: str) -> WebhookEvent | None:
        """Fetch a delivery by GitHub's ``X-GitHub-Delivery`` id.

        Args:
            delivery_id: The delivery id from the request headers.

        Returns:
            The recorded event, or ``None``.

        """
        normalized = str(delivery_id or "").strip()
        if not normalized:
            return None
        stmt = select(WebhookEvent).where(WebhookEvent.delivery_id == normalized).limit(1)
        return self.db.execute(stmt).scalars().first()

    def seen(self, delivery_id: str) -> bool:
        """Return ``True`` when this delivery has already been recorded.

        The cheap pre-check: only the id column is touched, so the hot webhook
        path costs one index probe.  :meth:`record` still handles the race, so a
        ``False`` here is a hint, not a guarantee.

        Args:
            delivery_id: The delivery id from the request headers.

        Returns:
            ``True`` if a row with that delivery id exists.

        """
        normalized = str(delivery_id or "").strip()
        if not normalized:
            return False
        stmt = select(WebhookEvent.id).where(WebhookEvent.delivery_id == normalized).limit(1)
        return self.db.execute(stmt).first() is not None

    def unprocessed(self, *, limit: int = 100) -> list[WebhookEvent]:
        """Return deliveries that have not been handled yet, oldest first.

        Used for triage: a delivery still sitting here with a
        ``processing_error`` is a bug worth replaying.

        Args:
            limit: Maximum rows.

        Returns:
            The unprocessed events.

        """
        stmt = (
            select(WebhookEvent)
            .where(WebhookEvent.processed.is_(False))
            .order_by(WebhookEvent.received_at.asc())
            .limit(max(int(limit), 1))
        )
        return list(self.db.execute(stmt).scalars().all())

    def count_unprocessed(self) -> int:
        """Return how many deliveries are still unhandled.

        Returns:
            The count of rows with ``processed = false``.

        """
        stmt = select(func.count(WebhookEvent.id)).where(WebhookEvent.processed.is_(False))
        return int(self.db.execute(stmt).scalar_one() or 0)

    # ----------------------------------------------------------------- writes --

    def record(
        self,
        delivery_id: str,
        event_type: str,
        action: str | None = None,
        payload: Mapping[str, Any] | None = None,
        *,
        installation_id: int | None = None,
        repository_full_name: str | None = None,
    ) -> tuple[WebhookEvent, bool]:
        """Record a delivery, treating a duplicate as "already seen".

        GitHub redelivers aggressively, and two application instances can be
        handed the *same* delivery at the same moment, so the check-then-insert
        race is real.  The insert therefore runs inside a ``SAVEPOINT``: if the
        unique constraint on ``delivery_id`` fires, only the savepoint is rolled
        back, the surrounding transaction survives, and the pre-existing row is
        returned with ``created=False``.  Callers can then return early instead
        of enqueuing a second analysis (ADR-0007).

        Args:
            delivery_id: GitHub's ``X-GitHub-Delivery`` id.
            event_type: The ``X-GitHub-Event`` value (``pull_request``, ...).
            action: The payload's ``action``, when it has one.
            payload: The verified request body, stored verbatim for replay.
            installation_id: Numeric GitHub installation id, when present.
            repository_full_name: ``"owner/name"``, when present.

        Returns:
            ``(event, created)`` -- ``created=False`` means this delivery had
            already been recorded and must not be processed again.

        Raises:
            ValueError: If ``delivery_id`` is empty.

        """
        normalized = str(delivery_id or "").strip()
        if not normalized:
            raise ValueError("delivery_id must not be empty")

        existing = self.get_by_delivery_id(normalized)
        if existing is not None:
            return existing, False

        event = WebhookEvent(
            delivery_id=normalized,
            event_type=str(event_type or "unknown"),
            action=(str(action) if action else None),
            installation_id=(int(installation_id) if installation_id else None),
            repository_full_name=(str(repository_full_name) if repository_full_name else None),
            payload=dict(payload or {}),
            processed=False,
        )
        try:
            with self.db.begin_nested():
                self.db.add(event)
                self.db.flush()
        except IntegrityError:
            # Another instance won the race between the check above and this
            # insert.  The savepoint rolled back; the outer transaction is fine.
            duplicate = self.get_by_delivery_id(normalized)
            if duplicate is not None:
                logger.info(
                    "webhook_delivery_duplicate",
                    delivery_id=normalized,
                    event_type=str(event_type),
                )
                return duplicate, False
            raise

        logger.info(
            "webhook_delivery_recorded",
            delivery_id=normalized,
            event_type=str(event_type),
            action=str(action) if action else None,
        )
        return event, True

    def mark_processed(
        self,
        event: WebhookEvent,
        error: Any = None,
        *,
        at: datetime | None = None,
    ) -> WebhookEvent:
        """Close out a delivery, successfully or with a recorded failure.

        ``processed`` is only set when there was no error, so a failed delivery
        stays visible to :meth:`unprocessed` and can be replayed.  The error text
        is redacted first -- an upstream failure can easily quote an
        ``Authorization`` header.

        Args:
            event: The delivery to close.
            error: Exception or message, when handling failed.
            at: Completion timestamp; defaults to now (UTC).

        Returns:
            The updated event.

        """
        redacted = redact_error(error) if error is not None else None
        return self.update(
            event,
            processed=redacted is None,
            processing_error=redacted,
            processed_at=at or datetime.now(tz=UTC),
        )

    def purge_before(self, cutoff: datetime) -> int:
        """Delete processed deliveries received before ``cutoff``.

        The audit log is unbounded by design; a scheduled task trims it.  Only
        successfully processed rows are removed, so failures stay available for
        triage.

        Args:
            cutoff: Delete processed rows received strictly before this instant.

        Returns:
            The number of rows deleted.

        """
        # SQLAlchemy types `Session.execute` as `Result[Any]`, but `rowcount` lives on
        # `CursorResult`, which is what a DML statement actually returns at runtime.
        result = cast(
            "CursorResult[Any]",
            self.db.execute(
                delete(WebhookEvent)
                .where(
                    WebhookEvent.processed.is_(True),
                    WebhookEvent.received_at < cutoff,
                )
                .execution_options(synchronize_session=False)
            ),
        )
        self.db.flush()
        deleted = int(result.rowcount or 0)
        if deleted:
            logger.info("webhook_events_purged", deleted=deleted)
        return deleted

    def get_for_installation(
        self,
        installation_id: int,
        *,
        limit: int = 50,
    ) -> list[WebhookEvent]:
        """Return recent deliveries for one GitHub installation, newest first.

        Args:
            installation_id: The numeric GitHub installation id.
            limit: Maximum rows.

        Returns:
            The matching events.

        """
        stmt = (
            select(WebhookEvent)
            .where(WebhookEvent.installation_id == int(installation_id))
            .order_by(WebhookEvent.received_at.desc())
            .limit(max(int(limit), 1))
        )
        return list(self.db.execute(stmt).scalars().all())
