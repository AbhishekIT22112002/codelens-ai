"""The :class:`PullRequest` model — a GitHub PR mirrored into CodeLens."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin
from app.models.enums import PullRequestStatus, sa_enum

if TYPE_CHECKING:
    from app.models.analysis_job import AnalysisJob
    from app.models.finding import Finding
    from app.models.pr_analysis import PRAnalysis
    from app.models.repository import Repository

__all__ = ["PullRequest"]


class PullRequest(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """A pull request CodeLens has seen, kept in sync from webhooks.

    ``head_sha`` moves every time ``pull_request.synchronize`` fires; each
    distinct ``(pull_request, head_sha)`` pair gets exactly one
    :class:`~app.models.pr_analysis.PRAnalysis`, which is what makes webhook
    redelivery idempotent.

    ``created_at`` is when CodeLens first recorded the PR; ``opened_at`` is
    GitHub's own timestamp.
    """

    __tablename__ = "pull_requests"
    __table_args__ = (
        UniqueConstraint(
            "repository_id",
            "github_pr_id",
            name="uq_pull_requests_repository_id_github_pr_id",
        ),
        Index("ix_pull_requests_repository_id", "repository_id"),
        Index("ix_pull_requests_number", "number"),
    )
    __repr_fields__ = ("number", "status")

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    github_pr_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    number: Mapped[int] = mapped_column(nullable=False)
    title: Mapped[str] = mapped_column(nullable=False)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_login: Mapped[str | None] = mapped_column(nullable=True)
    author_avatar_url: Mapped[str | None] = mapped_column(nullable=True)
    base_ref: Mapped[str] = mapped_column(nullable=False)
    head_ref: Mapped[str] = mapped_column(nullable=False)
    base_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    head_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[PullRequestStatus] = mapped_column(
        sa_enum(PullRequestStatus),
        nullable=False,
        default=PullRequestStatus.OPEN,
    )
    is_draft: Mapped[bool] = mapped_column(nullable=False, default=False)
    additions: Mapped[int] = mapped_column(nullable=False, default=0)
    deletions: Mapped[int] = mapped_column(nullable=False, default=0)
    changed_files: Mapped[int] = mapped_column(nullable=False, default=0)
    html_url: Mapped[str] = mapped_column(nullable=False)
    opened_at: Mapped[datetime | None] = mapped_column(nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    merged_at: Mapped[datetime | None] = mapped_column(nullable=True)

    repository: Mapped[Repository] = relationship(back_populates="pull_requests")
    analyses: Mapped[list[PRAnalysis]] = relationship(
        back_populates="pull_request",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    findings: Mapped[list[Finding]] = relationship(
        back_populates="pull_request",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    jobs: Mapped[list[AnalysisJob]] = relationship(
        back_populates="pull_request",
        passive_deletes=True,
    )

    @property
    def short_ref(self) -> str:
        """Human-facing PR reference, e.g. ``"#142"``."""
        return f"#{self.number}"
