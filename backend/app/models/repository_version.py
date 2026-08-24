"""The :class:`RepositoryVersion` model — one indexed commit snapshot."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, ReprMixin, TimestampMixin, UUIDMixin
from app.models.enums import RepositoryVersionStatus, sa_enum

if TYPE_CHECKING:
    from app.models.analysis_job import AnalysisJob
    from app.models.file import File
    from app.models.impact_analysis import ImpactAnalysis
    from app.models.relationship import Relationship
    from app.models.repository import Repository
    from app.models.symbol import Symbol

__all__ = ["RepositoryVersion"]


class RepositoryVersion(UUIDMixin, TimestampMixin, ReprMixin, Base):
    """An immutable, fully parsed snapshot of a repository at one commit.

    Files, symbols and relationships all hang off a version rather than off the
    repository, which is what makes incremental analysis possible: a pull
    request compares the version at ``base_sha`` with the version at
    ``head_sha`` and only recomputes what the diff touched.

    ``parent_version_id`` links a head snapshot back to the baseline it was
    derived from; ``is_baseline`` marks the default-branch snapshot that new
    pull requests are compared against.
    """

    __tablename__ = "repository_versions"
    __table_args__ = (
        UniqueConstraint(
            "repository_id",
            "commit_sha",
            name="uq_repository_versions_repository_id_commit_sha",
        ),
        Index("ix_repository_versions_commit_sha", "commit_sha"),
    )
    __repr_fields__ = ("commit_sha", "status")

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    branch: Mapped[str | None] = mapped_column(nullable=True)
    status: Mapped[RepositoryVersionStatus] = mapped_column(
        sa_enum(RepositoryVersionStatus),
        nullable=False,
        default=RepositoryVersionStatus.PENDING,
    )
    is_baseline: Mapped[bool] = mapped_column(nullable=False, default=False)
    parent_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    file_count: Mapped[int] = mapped_column(nullable=False, default=0)
    symbol_count: Mapped[int] = mapped_column(nullable=False, default=0)
    relationship_count: Mapped[int] = mapped_column(nullable=False, default=0)
    indexed_at: Mapped[datetime | None] = mapped_column(nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    repository: Mapped[Repository] = relationship(back_populates="versions")

    parent_version: Mapped[RepositoryVersion | None] = relationship(
        back_populates="child_versions",
        remote_side="RepositoryVersion.id",
    )
    child_versions: Mapped[list[RepositoryVersion]] = relationship(
        back_populates="parent_version",
        passive_deletes=True,
    )

    files: Mapped[list[File]] = relationship(
        back_populates="version",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    symbols: Mapped[list[Symbol]] = relationship(
        back_populates="version",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    relationships: Mapped[list[Relationship]] = relationship(
        back_populates="version",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    impact_analyses: Mapped[list[ImpactAnalysis]] = relationship(
        back_populates="repository_version",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    jobs: Mapped[list[AnalysisJob]] = relationship(
        back_populates="repository_version",
        passive_deletes=True,
    )
