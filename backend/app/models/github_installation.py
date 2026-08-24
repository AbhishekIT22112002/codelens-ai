"""The :class:`GitHubInstallation` model — one GitHub App installation."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from app.models.organization import Organization
    from app.models.repository import Repository

__all__ = ["GitHubInstallation"]


class GitHubInstallation(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """A GitHub App installation on a user account or organization.

    CodeLens never stores a long-lived GitHub credential: ``installation_id`` is
    all that is required to mint short-lived installation access tokens through
    ``app.services.github.app_auth.GitHubAppAuth``.

    ``suspended_at`` and ``deleted_at`` are set from the ``installation``
    webhook so that a suspended or uninstalled app stops being polled without
    losing its historical analyses.
    """

    __tablename__ = "github_installations"
    __table_args__ = (
        UniqueConstraint("installation_id", name="uq_github_installations_installation_id"),
        Index("ix_github_installations_installation_id", "installation_id"),
    )
    __repr_fields__ = ("installation_id", "account_login")

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    installation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    account_login: Mapped[str] = mapped_column(nullable=False)
    account_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    account_type: Mapped[str] = mapped_column(nullable=False)
    target_type: Mapped[str] = mapped_column(nullable=False)
    permissions: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)
    events: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    repository_selection: Mapped[str] = mapped_column(nullable=False, default="all")
    suspended_at: Mapped[datetime | None] = mapped_column(nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(nullable=True)

    organization: Mapped[Organization] = relationship(back_populates="installations")
    repositories: Mapped[list[Repository]] = relationship(
        back_populates="installation",
        passive_deletes=True,
    )
