"""The :class:`Symbol` model — a named code entity extracted from an AST."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedAtMixin, ReprMixin, UUIDMixin
from app.models.enums import Language, SymbolType, sa_enum

if TYPE_CHECKING:
    from app.models.file import File
    from app.models.finding import Finding
    from app.models.impact_analysis import ImpactAnalysis
    from app.models.metrics import SymbolMetrics
    from app.models.relationship import Relationship
    from app.models.repository_version import RepositoryVersion

__all__ = ["Symbol"]


class Symbol(UUIDMixin, CreatedAtMixin, ReprMixin, Base):
    """A function, class, method, endpoint or other named entity.

    ``qualified_name`` is the language-normalised dotted path produced by
    ``codelens_analyzer.extractors.symbols.qualified_name`` and is what the
    dependency graph resolves against; the graph node id used by the API and the
    frontend is ``f"{file.path}::{qualified_name}"``.

    ``body_fingerprint`` is a sha256 of the normalised body text.  Comparing it
    between two repository versions is how the diff analyser distinguishes a
    symbol that merely moved from one whose behaviour actually changed.

    ``repository_version_id`` is denormalised from ``file`` so that graph
    traversals and symbol search can be scoped to a snapshot without a join.
    """

    __tablename__ = "symbols"
    __table_args__ = (
        Index("ix_symbols_repository_version_id", "repository_version_id"),
        Index("ix_symbols_file_id", "file_id"),
        Index("ix_symbols_name", "name"),
        Index("ix_symbols_qualified_name", "qualified_name"),
        Index("ix_symbols_repository_version_id_name", "repository_version_id", "name"),
        Index(
            "ix_symbols_repository_version_id_qualified_name",
            "repository_version_id",
            "qualified_name",
        ),
    )
    __repr_fields__ = ("qualified_name", "type")

    repository_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(nullable=False)
    qualified_name: Mapped[str] = mapped_column(nullable=False)
    type: Mapped[SymbolType] = mapped_column(sa_enum(SymbolType), nullable=False)
    language: Mapped[Language] = mapped_column(sa_enum(Language), nullable=False)
    signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_line: Mapped[int] = mapped_column(nullable=False, default=0)
    end_line: Mapped[int] = mapped_column(nullable=False, default=0)
    start_byte: Mapped[int] = mapped_column(nullable=False, default=0)
    end_byte: Mapped[int] = mapped_column(nullable=False, default=0)
    parent_symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("symbols.id", ondelete="SET NULL"),
        nullable=True,
    )
    docstring: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_exported: Mapped[bool] = mapped_column(nullable=False, default=True)
    is_test: Mapped[bool] = mapped_column(nullable=False, default=False)
    is_async: Mapped[bool] = mapped_column(nullable=False, default=False)
    decorators: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    parameters: Mapped[list[Any]] = mapped_column(nullable=False, default=list)
    return_type: Mapped[str | None] = mapped_column(nullable=True)
    body_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)

    version: Mapped[RepositoryVersion] = relationship(back_populates="symbols")
    file: Mapped[File] = relationship(back_populates="symbols")

    parent_symbol: Mapped[Symbol | None] = relationship(
        back_populates="child_symbols",
        remote_side="Symbol.id",
    )
    child_symbols: Mapped[list[Symbol]] = relationship(
        back_populates="parent_symbol",
        passive_deletes=True,
    )

    metrics: Mapped[SymbolMetrics | None] = relationship(
        back_populates="symbol",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="selectin",
    )
    outgoing_relationships: Mapped[list[Relationship]] = relationship(
        back_populates="source_symbol",
        foreign_keys="Relationship.source_symbol_id",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    incoming_relationships: Mapped[list[Relationship]] = relationship(
        back_populates="target_symbol",
        foreign_keys="Relationship.target_symbol_id",
        passive_deletes=True,
    )
    findings: Mapped[list[Finding]] = relationship(
        back_populates="symbol",
        passive_deletes=True,
    )
    impact_analyses: Mapped[list[ImpactAnalysis]] = relationship(
        back_populates="root_symbol",
        passive_deletes=True,
    )
