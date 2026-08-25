"""Data access for :class:`~app.models.metrics.SymbolMetrics` and ``FileMetrics``.

Both tables are one-to-one satellites written once per indexing run, so this
module is mostly bulk inserts plus the two read shapes the product needs: the
per-symbol lookup the risk engine and the graph view use, and the hotspot
ranking the dashboard leads with.

A *hotspot* is where complexity meets change frequency: a file that is both
tangled and constantly edited is where defects actually live, which is why
``hotspot_score`` combines static complexity, Git churn and dependency
centrality rather than any one of them.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import func, insert, select

from app.core.logging import get_logger
from app.models.enums import Language
from app.models.file import File
from app.models.metrics import FileMetrics, SymbolMetrics
from app.models.symbol import Symbol
from app.repositories.base import DEFAULT_BULK_CHUNK_SIZE, BaseRepo, chunked

__all__ = ["DEFAULT_HIGH_COMPLEXITY", "HotspotRow", "MetricsRepo"]

logger = get_logger(__name__)

#: Cyclomatic complexity at or above which a symbol counts as "high complexity"
#: in :meth:`MetricsRepo.aggregate`.  Ten is the conventional threshold at which
#: a function stops fitting in a reviewer's head.
DEFAULT_HIGH_COMPLEXITY = 10

#: Default number of hotspots returned to the dashboard.
DEFAULT_HOTSPOT_LIMIT = 20


class HotspotRow(NamedTuple):
    """One ranked hotspot file, shaped to match ``app.schemas.repository.HotspotRead``.

    ``HotspotRead.model_validate(row)`` works directly on this tuple because the
    schema is configured with ``from_attributes=True``.
    """

    file_id: uuid.UUID
    path: str
    language: Language
    hotspot_score: float
    complexity: int
    loc: int
    fan_in: int
    fan_out: int
    commit_count: int
    churn_30d: int
    churn_90d: int
    author_count: int
    last_modified_at: datetime | None


class MetricsRepo(BaseRepo[SymbolMetrics]):
    """Data access for symbol and file metrics.

    The inherited :class:`~app.repositories.base.BaseRepo` methods (:meth:`get`,
    :meth:`list`, :meth:`count`, ...) operate on
    :class:`~app.models.metrics.SymbolMetrics`; the file-metrics side is reached
    through the explicitly named methods below.
    """

    model = SymbolMetrics
    #: The second table this data-access repository owns.
    file_model = FileMetrics

    # ----------------------------------------------------------------- writes --

    def bulk_insert_symbol_metrics(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        chunk_size: int = DEFAULT_BULK_CHUNK_SIZE,
    ) -> int:
        """Insert per-symbol metric rows in batches.

        Args:
            rows: One mapping per symbol; ``symbol_id`` is required and must
                reference a symbol written earlier in the same transaction.
            chunk_size: Rows per ``executemany`` batch.

        Returns:
            The number of rows inserted.

        Raises:
            ValueError: If a row has no ``symbol_id``.

        """
        prepared = [_prepare_metric_row(row, "symbol_id") for row in rows]
        if not prepared:
            return 0
        for batch in chunked(prepared, chunk_size):
            self.db.execute(insert(SymbolMetrics), list(batch))
        self.db.flush()
        logger.debug("symbol_metrics_bulk_inserted", count=len(prepared))
        return len(prepared)

    def bulk_insert_file_metrics(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        chunk_size: int = DEFAULT_BULK_CHUNK_SIZE,
    ) -> int:
        """Insert per-file metric rows in batches.

        Args:
            rows: One mapping per file; ``file_id`` is required.  The Git-history
                columns (``commit_count``, ``churn_30d``, ``churn_90d``,
                ``author_count``, ``last_modified_at``) may be omitted when
                history was unavailable -- they default to zero rather than to
                ``NULL`` so ``hotspot_score`` stays comparable.
            chunk_size: Rows per ``executemany`` batch.

        Returns:
            The number of rows inserted.

        Raises:
            ValueError: If a row has no ``file_id``.

        """
        prepared = [_prepare_metric_row(row, "file_id") for row in rows]
        if not prepared:
            return 0
        for batch in chunked(prepared, chunk_size):
            self.db.execute(insert(FileMetrics), list(batch))
        self.db.flush()
        logger.debug("file_metrics_bulk_inserted", count=len(prepared))
        return len(prepared)

    # ------------------------------------------------------------------ reads --

    def for_symbols(self, symbol_ids: Iterable[uuid.UUID]) -> list[SymbolMetrics]:
        """Fetch the metric rows of many symbols in one query.

        Args:
            symbol_ids: Symbols to look up; duplicates are collapsed.

        Returns:
            The matching metric rows.  Symbols indexed before the metrics stage
            ran simply have no row -- the list may be shorter than the input.

        """
        wanted = list(dict.fromkeys(symbol_ids))
        if not wanted:
            return []
        stmt = select(SymbolMetrics).where(SymbolMetrics.symbol_id.in_(wanted))
        return list(self.db.execute(stmt).scalars().all())

    def by_symbol_id(self, symbol_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, SymbolMetrics]:
        """Same as :meth:`for_symbols`, keyed by ``symbol_id``.

        The shape callers usually want: graph rendering and risk scoring both
        need ``metrics[symbol_id].cyclomatic_complexity`` rather than a list.

        Args:
            symbol_ids: Symbols to look up.

        Returns:
            ``{symbol_id: SymbolMetrics}``, missing entries meaning "not measured".

        """
        return {row.symbol_id: row for row in self.for_symbols(symbol_ids)}

    def for_files(self, file_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, FileMetrics]:
        """Fetch file metric rows, keyed by ``file_id``.

        Args:
            file_ids: Files to look up; duplicates are collapsed.

        Returns:
            ``{file_id: FileMetrics}``.

        """
        wanted = list(dict.fromkeys(file_ids))
        if not wanted:
            return {}
        stmt = select(FileMetrics).where(FileMetrics.file_id.in_(wanted))
        return {row.file_id: row for row in self.db.execute(stmt).scalars().all()}

    def hotspots(
        self,
        version_id: uuid.UUID,
        limit: int = DEFAULT_HOTSPOT_LIMIT,
        *,
        min_score: float = 0.0,
    ) -> list[HotspotRow]:
        """Rank a snapshot's files by hotspot score, worst first.

        Args:
            version_id: The snapshot to rank.
            limit: Maximum rows to return.
            min_score: Ignore files scoring below this.

        Returns:
            :class:`HotspotRow` tuples ready to be validated into
            ``HotspotRead``.

        """
        stmt = (
            select(
                File.id,
                File.path,
                File.language,
                FileMetrics.hotspot_score,
                FileMetrics.complexity,
                FileMetrics.loc,
                FileMetrics.fan_in,
                FileMetrics.fan_out,
                FileMetrics.commit_count,
                FileMetrics.churn_30d,
                FileMetrics.churn_90d,
                FileMetrics.author_count,
                FileMetrics.last_modified_at,
            )
            .join(FileMetrics, FileMetrics.file_id == File.id)
            .where(File.repository_version_id == version_id)
        )
        if min_score > 0.0:
            stmt = stmt.where(FileMetrics.hotspot_score >= float(min_score))
        stmt = stmt.order_by(
            FileMetrics.hotspot_score.desc(),
            FileMetrics.complexity.desc(),
            File.path.asc(),
        ).limit(max(int(limit), 1))
        return [HotspotRow(*row) for row in self.db.execute(stmt).all()]

    def aggregate(
        self,
        version_id: uuid.UUID,
        *,
        high_complexity_threshold: int = DEFAULT_HIGH_COMPLEXITY,
    ) -> dict[str, Any]:
        """Summarise a snapshot's complexity and size.

        Feeds the repository health scorecard and the ``complexity`` component of
        the risk score.  Everything is computed in SQL: a 200k-symbol snapshot is
        never loaded into memory just to average a column.

        Args:
            version_id: The snapshot to summarise.
            high_complexity_threshold: Cyclomatic complexity at or above which a
                symbol is counted as high-complexity.

        Returns:
            ``{"symbol_count", "avg_complexity", "max_complexity",
            "avg_cognitive_complexity", "max_cognitive_complexity",
            "avg_maintainability_index", "high_complexity_count", "total_loc",
            "file_count"}``.  Zeroes throughout for an empty snapshot.

        """
        threshold = max(int(high_complexity_threshold), 1)

        symbol_stats = self.db.execute(
            select(
                func.count(SymbolMetrics.id),
                func.coalesce(func.avg(SymbolMetrics.cyclomatic_complexity), 0.0),
                func.coalesce(func.max(SymbolMetrics.cyclomatic_complexity), 0),
                func.coalesce(func.avg(SymbolMetrics.cognitive_complexity), 0.0),
                func.coalesce(func.max(SymbolMetrics.cognitive_complexity), 0),
                func.coalesce(func.avg(SymbolMetrics.maintainability_index), 0.0),
            )
            .select_from(SymbolMetrics)
            .join(Symbol, Symbol.id == SymbolMetrics.symbol_id)
            .where(Symbol.repository_version_id == version_id)
        ).one()

        high_complexity_count = int(
            self.db.execute(
                select(func.count(SymbolMetrics.id))
                .select_from(SymbolMetrics)
                .join(Symbol, Symbol.id == SymbolMetrics.symbol_id)
                .where(
                    Symbol.repository_version_id == version_id,
                    SymbolMetrics.cyclomatic_complexity >= threshold,
                )
            ).scalar_one()
            or 0
        )

        file_stats = self.db.execute(
            select(func.count(File.id), func.coalesce(func.sum(File.loc), 0)).where(
                File.repository_version_id == version_id
            )
        ).one()

        return {
            "symbol_count": int(symbol_stats[0] or 0),
            "avg_complexity": round(float(symbol_stats[1] or 0.0), 2),
            "max_complexity": int(symbol_stats[2] or 0),
            "avg_cognitive_complexity": round(float(symbol_stats[3] or 0.0), 2),
            "max_cognitive_complexity": int(symbol_stats[4] or 0),
            "avg_maintainability_index": round(float(symbol_stats[5] or 0.0), 2),
            "high_complexity_count": high_complexity_count,
            "total_loc": int(file_stats[1] or 0),
            "file_count": int(file_stats[0] or 0),
        }

    def file_metrics_for_version(self, version_id: uuid.UUID) -> dict[uuid.UUID, FileMetrics]:
        """Return every file metric row of a snapshot, keyed by ``file_id``.

        Args:
            version_id: The snapshot to read.

        Returns:
            ``{file_id: FileMetrics}``.

        """
        stmt = (
            select(FileMetrics)
            .join(File, File.id == FileMetrics.file_id)
            .where(File.repository_version_id == version_id)
        )
        return {row.file_id: row for row in self.db.execute(stmt).scalars().all()}

    def symbol_metrics_for_version(self, version_id: uuid.UUID) -> dict[uuid.UUID, SymbolMetrics]:
        """Return every symbol metric row of a snapshot, keyed by ``symbol_id``.

        Args:
            version_id: The snapshot to read.

        Returns:
            ``{symbol_id: SymbolMetrics}``.

        """
        stmt = (
            select(SymbolMetrics)
            .join(Symbol, Symbol.id == SymbolMetrics.symbol_id)
            .where(Symbol.repository_version_id == version_id)
        )
        return {row.symbol_id: row for row in self.db.execute(stmt).scalars().all()}


def _prepare_metric_row(row: Mapping[str, Any], required_key: str) -> dict[str, Any]:
    """Normalise one metric mapping into an insertable row.

    Args:
        row: The caller's mapping.
        required_key: ``"symbol_id"`` or ``"file_id"``.

    Returns:
        The row with a client-side ``uuid4`` primary key applied.

    Raises:
        ValueError: If ``required_key`` is missing or empty.

    """
    prepared = dict(row)
    if not prepared.get(required_key):
        raise ValueError(f"every metrics row must carry a '{required_key}'")
    prepared.setdefault("id", uuid.uuid4())
    return prepared
