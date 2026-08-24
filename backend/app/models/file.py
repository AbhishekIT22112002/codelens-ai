"""The :class:`File` model — one source file inside a repository version."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedAtMixin, ReprMixin, UUIDMixin
from app.models.enums import Language, sa_enum

if TYPE_CHECKING:
    from app.models.metrics import FileMetrics
    from app.models.relationship import Relationship
    from app.models.repository_version import RepositoryVersion
    from app.models.symbol import Symbol

__all__ = ["File"]


class File(UUIDMixin, CreatedAtMixin, ReprMixin, Base):
    """A discovered source file, scoped to a single repository version.

    ``path`` is always repository-relative and uses forward slashes.
    ``content_hash`` is the sha256 of the raw bytes, which lets the indexer skip
    re-parsing files that are byte-identical to the previous version.

    ``is_test`` / ``is_generated`` / ``is_vendored`` come from
    ``codelens_analyzer.languages`` and are used to keep vendored and generated
    code out of risk scoring and out of the LLM context budget.
    """

    __tablename__ = "files"
    __table_args__ = (
        UniqueConstraint(
            "repository_version_id",
            "path",
            name="uq_files_repository_version_id_path",
        ),
        Index("ix_files_path", "path"),
    )
    __repr_fields__ = ("path", "language")

    repository_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    path: Mapped[str] = mapped_column(nullable=False)
    language: Mapped[Language] = mapped_column(sa_enum(Language), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(nullable=False, default=0)
    loc: Mapped[int] = mapped_column(nullable=False, default=0)
    is_test: Mapped[bool] = mapped_column(nullable=False, default=False)
    is_generated: Mapped[bool] = mapped_column(nullable=False, default=False)
    is_vendored: Mapped[bool] = mapped_column(nullable=False, default=False)

    version: Mapped[RepositoryVersion] = relationship(back_populates="files")
    symbols: Mapped[list[Symbol]] = relationship(
        back_populates="file",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    metrics: Mapped[FileMetrics | None] = relationship(
        back_populates="file",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )
    source_relationships: Mapped[list[Relationship]] = relationship(
        back_populates="source_file",
        foreign_keys="Relationship.source_file_id",
        passive_deletes=True,
    )
    target_relationships: Mapped[list[Relationship]] = relationship(
        back_populates="target_file",
        foreign_keys="Relationship.target_file_id",
        passive_deletes=True,
    )
