"""The :class:`ImpactAnalysis` model — a cached blast-radius computation."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedAtMixin, ReprMixin, UUIDMixin
from app.models.enums import RiskLevel, sa_enum

if TYPE_CHECKING:
    from app.models.repository import Repository
    from app.models.repository_version import RepositoryVersion
    from app.models.symbol import Symbol

__all__ = ["ImpactAnalysis"]


class ImpactAnalysis(UUIDMixin, CreatedAtMixin, ReprMixin, Base):
    """A stored answer to "what breaks if I change this?".

    Produced by ``app.services.analysis.impact.compute_impact`` from a recursive
    walk of ``relationships`` outward from ``root_symbol_id``.  ``blast_radius``
    is the composite score the dashboard and the risk engine consume;
    ``graph`` holds the serialised ``GraphResponse`` (nodes, edges, stats,
    cycles) so the impact page can be re-rendered without recomputing the walk.

    ``root_symbol_id`` is nullable and ``root_qualified_name`` is always set, so
    a stored analysis stays readable after its repository version is re-indexed
    and the underlying symbol row is replaced.
    """

    __tablename__ = "impact_analyses"
    __table_args__ = (Index("ix_impact_analyses_repository_id", "repository_id"),)
    __repr_fields__ = ("root_qualified_name", "blast_radius", "risk_level")

    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    repository_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    root_symbol_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("symbols.id", ondelete="SET NULL"),
        nullable=True,
    )
    root_qualified_name: Mapped[str] = mapped_column(nullable=False)
    direct_dependents: Mapped[int] = mapped_column(nullable=False, default=0)
    indirect_dependents: Mapped[int] = mapped_column(nullable=False, default=0)
    max_depth: Mapped[int] = mapped_column(nullable=False, default=0)
    files_affected: Mapped[int] = mapped_column(nullable=False, default=0)
    apis_affected: Mapped[int] = mapped_column(nullable=False, default=0)
    tests_affected: Mapped[int] = mapped_column(nullable=False, default=0)
    blast_radius: Mapped[int] = mapped_column(nullable=False, default=0)
    risk_level: Mapped[RiskLevel] = mapped_column(
        sa_enum(RiskLevel),
        nullable=False,
        default=RiskLevel.LOW,
    )
    graph: Mapped[dict[str, Any]] = mapped_column(nullable=False, default=dict)

    repository: Mapped[Repository] = relationship(back_populates="impact_analyses")
    repository_version: Mapped[RepositoryVersion] = relationship(back_populates="impact_analyses")
    root_symbol: Mapped[Symbol | None] = relationship(back_populates="impact_analyses")
