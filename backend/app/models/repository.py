"""The :class:`Repository` model — a connected Git repository."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, ForeignKey, Index, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin

if TYPE_CHECKING:
    from app.models.analysis_job import AnalysisJob
    from app.models.conversation import Conversation
    from app.models.finding import Finding
    from app.models.github_installation import GitHubInstallation
    from app.models.impact_analysis import ImpactAnalysis
    from app.models.organization import Organization
    from app.models.pr_analysis import PRAnalysis
    from app.models.pull_request import PullRequest
    from app.models.repository_version import RepositoryVersion
    from app.models.risk_profile import RiskProfile

__all__ = ["Repository"]


class Repository(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """A Git repository CodeLens has been asked to analyse.

    ``installation_id`` is the CodeLens primary key of the
    :class:`~app.models.github_installation.GitHubInstallation` that grants
    access, *not* the numeric GitHub installation id.  It is nullable because a
    repository may also be connected from a public clone URL when the GitHub App
    is not configured (see the graceful-degradation rules in the build
    contract).

    ``last_indexed_sha`` records the commit of the most recent successfully
    indexed :class:`~app.models.repository_version.RepositoryVersion` and is the
    default baseline for incremental pull-request analysis.
    """

    __tablename__ = "repositories"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "github_repo_id",
            name="uq_repositories_organization_id_github_repo_id",
        ),
        Index("ix_repositories_full_name", "full_name"),
    )
    __repr_fields__ = ("full_name", "default_branch")

    organization_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    installation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("github_installations.id", ondelete="SET NULL"),
        nullable=True,
    )
    github_repo_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    full_name: Mapped[str] = mapped_column(nullable=False)
    name: Mapped[str] = mapped_column(nullable=False)
    owner: Mapped[str] = mapped_column(nullable=False)
    default_branch: Mapped[str] = mapped_column(nullable=False, default="main")
    is_private: Mapped[bool] = mapped_column(nullable=False, default=False)
    clone_url: Mapped[str] = mapped_column(nullable=False)
    html_url: Mapped[str] = mapped_column(nullable=False)
    primary_language: Mapped[str | None] = mapped_column(nullable=True)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)
    analysis_enabled: Mapped[bool] = mapped_column(nullable=False, default=True)
    last_indexed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    last_indexed_sha: Mapped[str | None] = mapped_column(nullable=True)
    risk_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("risk_profiles.id", ondelete="SET NULL"),
        nullable=True,
    )
    settings: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)

    organization: Mapped[Organization] = relationship(back_populates="repositories")
    installation: Mapped[GitHubInstallation | None] = relationship(back_populates="repositories")
    risk_profile: Mapped[RiskProfile | None] = relationship(back_populates="repositories")

    versions: Mapped[list[RepositoryVersion]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    pull_requests: Mapped[list[PullRequest]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    pr_analyses: Mapped[list[PRAnalysis]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    findings: Mapped[list[Finding]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    jobs: Mapped[list[AnalysisJob]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    impact_analyses: Mapped[list[ImpactAnalysis]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    conversations: Mapped[list[Conversation]] = relationship(
        back_populates="repository",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
