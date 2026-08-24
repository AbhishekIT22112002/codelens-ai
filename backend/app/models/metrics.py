"""Per-symbol and per-file metric rows produced by the indexer.

Both tables are one-to-one satellites of their parent row, kept separate so a
graph traversal over ``symbols`` never has to drag ten numeric columns along.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, CreatedAtMixin, ReprMixin, UUIDMixin

if TYPE_CHECKING:
    from app.models.file import File
    from app.models.symbol import Symbol

__all__ = ["FileMetrics", "SymbolMetrics"]


class SymbolMetrics(UUIDMixin, CreatedAtMixin, ReprMixin, Base):
    """Static complexity and coupling metrics for a single symbol.

    ``fan_in`` / ``fan_out`` are computed from the dependency graph rather than
    from the AST; ``instability`` is ``fan_out / (fan_in + fan_out)`` (0.0 when
    the symbol has no edges at all) and ``maintainability_index`` is the
    conventional 0-100 Halstead/complexity/LOC composite.
    """

    __tablename__ = "symbol_metrics"
    __table_args__ = (UniqueConstraint("symbol_id", name="uq_symbol_metrics_symbol_id"),)
    __repr_fields__ = ("symbol_id", "cyclomatic_complexity")

    symbol_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("symbols.id", ondelete="CASCADE"),
        nullable=False,
    )
    cyclomatic_complexity: Mapped[int] = mapped_column(nullable=False, default=0)
    cognitive_complexity: Mapped[int] = mapped_column(nullable=False, default=0)
    loc: Mapped[int] = mapped_column(nullable=False, default=0)
    parameter_count: Mapped[int] = mapped_column(nullable=False, default=0)
    max_nesting_depth: Mapped[int] = mapped_column(nullable=False, default=0)
    fan_in: Mapped[int] = mapped_column(nullable=False, default=0)
    fan_out: Mapped[int] = mapped_column(nullable=False, default=0)
    instability: Mapped[float] = mapped_column(nullable=False, default=0.0)
    maintainability_index: Mapped[float] = mapped_column(nullable=False, default=0.0)

    symbol: Mapped[Symbol] = relationship(back_populates="metrics")


class FileMetrics(UUIDMixin, CreatedAtMixin, ReprMixin, Base):
    """Static and historical metrics for a single file.

    The ``churn_*``, ``commit_count`` and ``author_count`` columns come from Git
    history (``codelens_analyzer.git.history``) and feed ``hotspot_score``, the
    combination of complexity, change frequency and dependency centrality that
    the dashboard's hotspot list ranks on.
    """

    __tablename__ = "file_metrics"
    __table_args__ = (UniqueConstraint("file_id", name="uq_file_metrics_file_id"),)
    __repr_fields__ = ("file_id", "hotspot_score")

    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"),
        nullable=False,
    )
    loc: Mapped[int] = mapped_column(nullable=False, default=0)
    complexity: Mapped[int] = mapped_column(nullable=False, default=0)
    fan_in: Mapped[int] = mapped_column(nullable=False, default=0)
    fan_out: Mapped[int] = mapped_column(nullable=False, default=0)
    commit_count: Mapped[int] = mapped_column(nullable=False, default=0)
    churn_30d: Mapped[int] = mapped_column(nullable=False, default=0)
    churn_90d: Mapped[int] = mapped_column(nullable=False, default=0)
    author_count: Mapped[int] = mapped_column(nullable=False, default=0)
    last_modified_at: Mapped[datetime | None] = mapped_column(nullable=True)
    hotspot_score: Mapped[float] = mapped_column(nullable=False, default=0.0)

    file: Mapped[File] = relationship(back_populates="metrics")
