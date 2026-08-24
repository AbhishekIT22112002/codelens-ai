"""The :class:`WebhookEvent` model — the raw GitHub delivery audit log."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import BigInteger, DateTime, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, ReprMixin, UUIDMixin

__all__ = ["WebhookEvent"]


class WebhookEvent(UUIDMixin, ReprMixin, Base):
    """A single verified GitHub webhook delivery, persisted before dispatch.

    ``POST /webhooks/github`` verifies the HMAC signature, writes this row, and
    returns immediately; all real work happens in Celery.  The unique constraint
    on ``delivery_id`` (GitHub's ``X-GitHub-Delivery`` header) makes redelivery a
    no-op, and keeping the full ``payload`` means a bug in event handling can be
    replayed without asking GitHub to resend.

    ``processed`` flips once handling succeeded; ``processing_error`` holds the
    last failure so unprocessed deliveries can be triaged.
    """

    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint("delivery_id", name="uq_webhook_events_delivery_id"),
        Index("ix_webhook_events_delivery_id", "delivery_id"),
        Index("ix_webhook_events_event_type", "event_type"),
    )
    __repr_fields__ = ("event_type", "action", "processed")

    delivery_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(nullable=False)
    action: Mapped[str | None] = mapped_column(nullable=True)
    installation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    repository_full_name: Mapped[str | None] = mapped_column(nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    processed: Mapped[bool] = mapped_column(nullable=False, default=False)
    processing_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=sa.func.now(),
        nullable=False,
    )
    processed_at: Mapped[datetime | None] = mapped_column(nullable=True)
