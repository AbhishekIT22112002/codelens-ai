"""Data access for :class:`~app.models.impact_analysis.ImpactAnalysis`.

A stored answer to "what breaks if I change this?".  The walk itself lives in
:meth:`app.repositories.relationship.RelationshipRepo.dependents`; this module
only persists the result so the impact page can be re-rendered -- and the
history compared -- without recomputing a recursive CTE on every page load.

``root_qualified_name`` is always written even when ``root_symbol_id`` is, because
re-indexing a repository replaces every symbol row: the UUID goes stale, the name
does not.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import Select, select

from app.core.logging import get_logger
from app.models.enums import RiskLevel
from app.models.impact_analysis import ImpactAnalysis
from app.repositories.base import BaseRepo

__all__ = ["DEFAULT_RECENT_LIMIT", "ImpactRepo"]

logger = get_logger(__name__)

#: Default number of stored analyses :meth:`ImpactRepo.recent` returns.
DEFAULT_RECENT_LIMIT = 10


class ImpactRepo(BaseRepo[ImpactAnalysis]):
    """Data access for cached blast-radius computations."""

    model = ImpactAnalysis

    def record(
        self,
        *,
        repository_id: uuid.UUID,
        repository_version_id: uuid.UUID,
        root_qualified_name: str,
        root_symbol_id: uuid.UUID | None = None,
        direct_dependents: int = 0,
        indirect_dependents: int = 0,
        max_depth: int = 0,
        files_affected: int = 0,
        apis_affected: int = 0,
        tests_affected: int = 0,
        blast_radius: int = 0,
        risk_level: RiskLevel | str = RiskLevel.LOW,
        graph: Mapping[str, Any] | None = None,
    ) -> ImpactAnalysis:
        """Persist one computed impact analysis.

        Args:
            repository_id: The repository the analysis belongs to.
            repository_version_id: The snapshot that was traversed.
            root_qualified_name: Qualified name of the symbol the walk started
                from -- always stored, so the row survives a re-index.
            root_symbol_id: The symbol row, when it still exists.
            direct_dependents: Symbols one hop away.
            indirect_dependents: Symbols reached at depth two or more.
            max_depth: Deepest hop reached.
            files_affected: Distinct files containing an affected symbol.
            apis_affected: Affected symbols that are API endpoints.
            tests_affected: Affected symbols that live in tests.
            blast_radius: Composite score the dashboard and risk engine consume.
            graph: Serialised ``GraphResponse`` (nodes, edges, stats, cycles) so
                the page can be redrawn without recomputing the walk.

        Returns:
            The stored analysis, flushed.

        """
        analysis = self.create(
            repository_id=repository_id,
            repository_version_id=repository_version_id,
            root_symbol_id=root_symbol_id,
            root_qualified_name=str(root_qualified_name),
            direct_dependents=int(direct_dependents),
            indirect_dependents=int(indirect_dependents),
            max_depth=int(max_depth),
            files_affected=int(files_affected),
            apis_affected=int(apis_affected),
            tests_affected=int(tests_affected),
            blast_radius=int(blast_radius),
            risk_level=RiskLevel(risk_level),
            graph=dict(graph or {}),
        )
        logger.info(
            "impact_analysis_recorded",
            repository_id=str(repository_id),
            root=str(root_qualified_name),
            blast_radius=int(blast_radius),
        )
        return analysis

    def recent(
        self,
        repository_id: uuid.UUID,
        limit: int = DEFAULT_RECENT_LIMIT,
    ) -> list[ImpactAnalysis]:
        """Return a repository's most recent impact analyses.

        Args:
            repository_id: The repository to inspect.
            limit: Maximum rows.

        Returns:
            The stored analyses, newest first.

        """
        stmt = self.for_repository(repository_id).limit(max(int(limit), 1))
        return list(self.db.execute(stmt).scalars().all())

    def for_repository(self, repository_id: uuid.UUID) -> Select[tuple[ImpactAnalysis]]:
        """Return ``select(ImpactAnalysis)`` filtered to one repository.

        Args:
            repository_id: The repository to scope to.

        Returns:
            A scoped statement, newest first.

        """
        return (
            select(ImpactAnalysis)
            .where(ImpactAnalysis.repository_id == repository_id)
            .order_by(ImpactAnalysis.created_at.desc())
        )

    def latest_for_symbol(
        self,
        repository_version_id: uuid.UUID,
        root_qualified_name: str,
    ) -> ImpactAnalysis | None:
        """Return the last analysis computed for a symbol in a snapshot.

        Lets the interactive impact endpoint answer instantly when nothing has
        changed since the previous request for the same symbol.

        Args:
            repository_version_id: The snapshot the walk ran against.
            root_qualified_name: Qualified name of the root symbol.

        Returns:
            The most recent matching analysis, or ``None``.

        """
        stmt = (
            select(ImpactAnalysis)
            .where(
                ImpactAnalysis.repository_version_id == repository_version_id,
                ImpactAnalysis.root_qualified_name == str(root_qualified_name),
            )
            .order_by(ImpactAnalysis.created_at.desc())
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()
