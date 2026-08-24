"""The :class:`Relationship` model — one edge of the dependency graph."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedAtMixin, ReprMixin, UUIDMixin
from app.models.enums import RelationshipType, sa_enum

if TYPE_CHECKING:
    from app.models.file import File
    from app.models.repository_version import RepositoryVersion
    from app.models.symbol import Symbol

__all__ = ["Relationship"]


class Relationship(UUIDMixin, CreatedAtMixin, ReprMixin, Base):
    """A directed edge between two symbols in a repository version.

    Edges are stored even when the target could not be resolved to a concrete
    symbol: ``resolved`` is then ``False``, ``target_symbol_id`` is ``NULL``, and
    ``target_name`` / ``target_module`` preserve what the parser saw.  That
    keeps unresolved third-party calls visible in the graph and lets a later
    indexing pass upgrade them without re-parsing.

    ``confidence`` is the resolver's certainty in the edge (1.0 for a direct
    import-resolved call, lower for heuristic name matches) and is used to damp
    the blast-radius contribution of speculative edges.

    Traversals use ``app.repositories.relationship.RelationshipRepo`` which
    walks these rows with a PostgreSQL ``WITH RECURSIVE`` CTE.
    """

    __tablename__ = "relationships"
    __table_args__ = (
        Index("ix_relationships_repository_version_id", "repository_version_id"),
        Index("ix_relationships_source_symbol_id", "source_symbol_id"),
        Index("ix_relationships_target_symbol_id", "target_symbol_id"),
        Index("ix_relationships_type", "type"),
    )
    __repr_fields__ = ("type", "target_name")

    repository_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    source_symbol_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("symbols.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("symbols.id", ondelete="SET NULL"),
        nullable=True,
    )
    target_name: Mapped[str | None] = mapped_column(nullable=True)
    target_module: Mapped[str | None] = mapped_column(nullable=True)
    type: Mapped[RelationshipType] = mapped_column(
        sa_enum(RelationshipType),
        nullable=False,
    )
    resolved: Mapped[bool] = mapped_column(nullable=False, default=False)
    confidence: Mapped[float] = mapped_column(nullable=False, default=1.0)
    source_file_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("files.id", ondelete="SET NULL"),
        nullable=True,
    )
    target_file_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("files.id", ondelete="SET NULL"),
        nullable=True,
    )
    line: Mapped[int | None] = mapped_column(nullable=True)

    version: Mapped[RepositoryVersion] = relationship(back_populates="relationships")
    source_symbol: Mapped[Symbol] = relationship(
        back_populates="outgoing_relationships",
        foreign_keys=[source_symbol_id],
    )
    target_symbol: Mapped[Symbol | None] = relationship(
        back_populates="incoming_relationships",
        foreign_keys=[target_symbol_id],
    )
    source_file: Mapped[File | None] = relationship(
        back_populates="source_relationships",
        foreign_keys=[source_file_id],
    )
    target_file: Mapped[File | None] = relationship(
        back_populates="target_relationships",
        foreign_keys=[target_file_id],
    )
