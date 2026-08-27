"""Data access for :class:`~app.models.repository_version.RepositoryVersion`.

A version is one immutable, fully parsed snapshot of a Git repository at a
commit.  Files, symbols and relationships hang off a *version*, never off the
repository, which is what makes incremental pull-request analysis possible
(ADR-0016): a PR compares the snapshot at ``base_sha`` with a re-parse of only
the files its diff touched.

The lifecycle is ``PENDING -> INDEXING -> INDEXED`` (or ``FAILED``), driven by
:meth:`VersionRepo.mark`.  Only an ``INDEXED`` version is ever served to the
dashboard or used as an analysis baseline.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, delete, or_, select

from app.core.logging import get_logger
from app.models.enums import RepositoryVersionStatus
from app.models.file import File
from app.models.relationship import Relationship
from app.models.repository import Repository
from app.models.repository_version import RepositoryVersion
from app.repositories.base import BaseRepo, redact_error

__all__ = ["DEFAULT_VERSIONS_KEPT", "VersionRepo"]

logger = get_logger(__name__)

#: How many snapshots per repository :meth:`VersionRepo.prune_old` keeps.
DEFAULT_VERSIONS_KEPT = 5


class VersionRepo(BaseRepo[RepositoryVersion]):
    """Data access for indexed repository snapshots."""

    model = RepositoryVersion

    # ------------------------------------------------------------------ reads --

    def for_repository(self, repository_id: uuid.UUID) -> Select[tuple[RepositoryVersion]]:
        """Return ``select(RepositoryVersion)`` filtered to one repository.

        Args:
            repository_id: The repository whose snapshots to select.

        Returns:
            A scoped statement, newest first.

        """
        return (
            select(RepositoryVersion)
            .where(RepositoryVersion.repository_id == repository_id)
            .order_by(RepositoryVersion.created_at.desc())
        )

    def get_by_sha(self, repository_id: uuid.UUID, commit_sha: str) -> RepositoryVersion | None:
        """Fetch the snapshot of one commit.

        ``(repository_id, commit_sha)`` is unique, so this is the idempotency
        guard that stops two concurrent index jobs creating rival snapshots of
        the same commit.

        Args:
            repository_id: The repository the commit belongs to.
            commit_sha: Full 40-character commit sha.

        Returns:
            The version, or ``None``.

        """
        normalized = str(commit_sha or "").strip()
        if not normalized:
            return None
        stmt = (
            select(RepositoryVersion)
            .where(
                RepositoryVersion.repository_id == repository_id,
                RepositoryVersion.commit_sha == normalized,
            )
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def latest_indexed(
        self,
        repository_id: uuid.UUID,
        *,
        organization_id: uuid.UUID | None = None,
    ) -> RepositoryVersion | None:
        """Return the most recently indexed snapshot of a repository.

        Args:
            repository_id: The repository to inspect.
            organization_id: When given, the statement is joined to
                ``repositories`` and filtered on the tenant, so an unverified id
                cannot read another organization's index (ADR-0014).

        Returns:
            The newest ``INDEXED`` version, or ``None`` when there is none.

        """
        stmt = select(RepositoryVersion).where(
            RepositoryVersion.repository_id == repository_id,
            RepositoryVersion.status == RepositoryVersionStatus.INDEXED,
        )
        stmt = self._scope_to_org(stmt, organization_id)
        stmt = stmt.order_by(
            RepositoryVersion.indexed_at.desc().nulls_last(),
            RepositoryVersion.created_at.desc(),
        ).limit(1)
        return self.db.execute(stmt).scalars().first()

    def baseline(
        self,
        repository_id: uuid.UUID,
        *,
        organization_id: uuid.UUID | None = None,
    ) -> RepositoryVersion | None:
        """Return the snapshot a pull request should be compared against.

        The baseline is the latest ``INDEXED`` version sitting on the
        repository's **default branch**; a version explicitly flagged
        ``is_baseline`` wins over one merely matching the branch name, which is
        what lets an operator pin a baseline by hand.  Falls back to nothing
        rather than to an arbitrary feature-branch snapshot -- comparing a PR
        against another PR's index would produce nonsense impact.

        Args:
            repository_id: The repository to inspect.
            organization_id: Optional tenant filter (see :meth:`latest_indexed`).

        Returns:
            The baseline version, or ``None`` when the default branch has never
            been indexed.

        """
        stmt = (
            select(RepositoryVersion)
            .join(Repository, Repository.id == RepositoryVersion.repository_id)
            .where(
                RepositoryVersion.repository_id == repository_id,
                RepositoryVersion.status == RepositoryVersionStatus.INDEXED,
                or_(
                    RepositoryVersion.is_baseline.is_(True),
                    RepositoryVersion.branch == Repository.default_branch,
                ),
            )
        )
        if organization_id is not None:
            stmt = stmt.where(Repository.organization_id == organization_id)
        stmt = stmt.order_by(
            RepositoryVersion.is_baseline.desc(),
            RepositoryVersion.indexed_at.desc().nulls_last(),
            RepositoryVersion.created_at.desc(),
        ).limit(1)
        return self.db.execute(stmt).scalars().first()

    def list_for_repository(
        self,
        repository_id: uuid.UUID,
        *,
        status: RepositoryVersionStatus | None = None,
        limit: int | None = None,
    ) -> list[RepositoryVersion]:
        """Return a repository's snapshots, newest first.

        Args:
            repository_id: The repository to list.
            status: Optional status filter.
            limit: Maximum number of rows.

        Returns:
            The matching versions.

        """
        stmt = self.for_repository(repository_id)
        if status is not None:
            stmt = stmt.where(RepositoryVersion.status == status)
        if limit is not None:
            stmt = stmt.limit(int(limit))
        return list(self.db.execute(stmt).scalars().all())

    # ----------------------------------------------------------------- writes --

    def clear_index(self, version_id: uuid.UUID) -> int:
        """Delete everything a previous index wrote for this snapshot.

        ``create_pending`` is idempotent on the version ROW -- a retried job gets the
        existing snapshot back rather than tripping the ``(repository_id, commit_sha)``
        unique constraint. That is only half of idempotent: the snapshot still has the
        files, symbols and edges the previous attempt inserted, so the next
        ``bulk_insert`` collides on ``(repository_version_id, path)``:

            duplicate key value violates unique constraint
            "uq_files_repository_version_id_path"

        Which is what any re-analysis of an already-indexed commit hit -- a retry after a
        crash, a cancel followed by a retry, or simply pressing Analyze twice.

        Deleting ``files`` cascades to symbols and to both metrics tables; relationships
        carry their own ``repository_version_id`` and are removed directly. Vector points
        are keyed by version too and are replaced by the indexer's own upsert.

        Returns:
            Rows deleted from ``files`` -- zero on a genuinely fresh snapshot.
        """
        self.db.execute(
            delete(Relationship).where(Relationship.repository_version_id == version_id)
        )
        result = self.db.execute(delete(File).where(File.repository_version_id == version_id))
        self.db.flush()
        deleted = int(result.rowcount or 0)
        if deleted:
            logger.info("version.index_cleared", version_id=str(version_id), files=deleted)
        return deleted

    def create_pending(
        self,
        repository_id: uuid.UUID,
        commit_sha: str,
        branch: str | None = None,
        *,
        parent_version_id: uuid.UUID | None = None,
        is_baseline: bool = False,
    ) -> RepositoryVersion:
        """Create (or return) the ``PENDING`` snapshot for a commit.

        Idempotent: if a version for ``commit_sha`` already exists it is
        returned untouched, so a retried job never trips the
        ``(repository_id, commit_sha)`` unique constraint or orphans a
        half-written index.

        Args:
            repository_id: The repository being indexed.
            commit_sha: Full commit sha to snapshot.
            branch: Branch the commit was reached from, if known.
            parent_version_id: Baseline this snapshot was derived from.
            is_baseline: Mark the snapshot as the comparison baseline.

        Returns:
            The pending (or pre-existing) version, flushed.

        Raises:
            ValueError: If ``commit_sha`` is empty.

        """
        normalized = str(commit_sha or "").strip()
        if not normalized:
            raise ValueError("commit_sha must not be empty")

        existing = self.get_by_sha(repository_id, normalized)
        if existing is not None:
            return existing

        return self.create(
            repository_id=repository_id,
            commit_sha=normalized,
            branch=(branch or None),
            status=RepositoryVersionStatus.PENDING,
            is_baseline=is_baseline,
            parent_version_id=parent_version_id,
        )

    def mark(
        self,
        version: RepositoryVersion,
        status: RepositoryVersionStatus,
        **fields: Any,
    ) -> RepositoryVersion:
        """Move a snapshot to ``status`` and apply any extra column values.

        Two conveniences are applied so callers cannot forget them:

        * moving to ``INDEXED`` stamps ``indexed_at`` (unless supplied) and
          clears any earlier ``error``;
        * an ``error`` passed for any status is run through
          :func:`~app.repositories.base.redact_error` first, because indexing
          failures routinely quote a tokenised clone URL.

        Args:
            version: The snapshot to transition.
            status: The new status.
            **fields: Extra columns to set (``duration_ms``, ``error``,
                ``branch``, ``is_baseline``, ...).

        Returns:
            The updated version.

        """
        values = dict(fields)
        if "error" in values:
            values["error"] = redact_error(values["error"])
        if status is RepositoryVersionStatus.INDEXED:
            values.setdefault("indexed_at", datetime.now(tz=UTC))
            values.setdefault("error", None)
        return self.update(version, status=status, **values)

    def set_counts(
        self,
        version: RepositoryVersion,
        files: int,
        symbols: int,
        relationships: int,
    ) -> RepositoryVersion:
        """Store the row counts an indexing run produced.

        These are denormalised on purpose: the dashboard reads them constantly
        and counting 200k symbols on every page load is not acceptable.

        Args:
            version: The snapshot that was indexed.
            files: Number of ``files`` rows written.
            symbols: Number of ``symbols`` rows written.
            relationships: Number of ``relationships`` rows written.

        Returns:
            The updated version.

        """
        return self.update(
            version,
            file_count=int(files),
            symbol_count=int(symbols),
            relationship_count=int(relationships),
        )

    def set_baseline(self, version: RepositoryVersion) -> RepositoryVersion:
        """Make ``version`` the sole baseline snapshot of its repository.

        Args:
            version: The snapshot to promote.

        Returns:
            The updated version.

        """
        others = self.db.execute(
            select(RepositoryVersion).where(
                RepositoryVersion.repository_id == version.repository_id,
                RepositoryVersion.is_baseline.is_(True),
                RepositoryVersion.id != version.id,
            )
        ).scalars()
        for other in others:
            other.is_baseline = False
        return self.update(version, is_baseline=True)

    def prune_old(
        self,
        repository_id: uuid.UUID,
        keep: int = DEFAULT_VERSIONS_KEPT,
    ) -> list[uuid.UUID]:
        """Delete stale snapshots and report which ids went away.

        Every version carries its own copy of the file, symbol and relationship
        tables, so an actively analysed repository accumulates them fast.  The
        newest ``keep`` snapshots are retained, along with the current baseline
        and the latest indexed version regardless of age -- deleting either would
        strand pull-request analysis.

        The deleted ids are returned because the same snapshots have vectors in
        Qdrant (ADR-0010); the caller is expected to hand them to
        ``QdrantStore.delete_version`` so the vector store does not drift.
        Rows in ``files``/``symbols``/``relationships`` are removed by the
        database's ``ON DELETE CASCADE``, not by the ORM.

        Args:
            repository_id: The repository to prune.
            keep: How many recent snapshots to retain (minimum 1).

        Returns:
            The ids of the deleted versions, newest first.  Empty when nothing
            was old enough to remove.

        """
        keep_count = max(int(keep), 1)
        versions = list(
            self.db.execute(
                select(
                    RepositoryVersion.id,
                    RepositoryVersion.status,
                    RepositoryVersion.is_baseline,
                )
                .where(RepositoryVersion.repository_id == repository_id)
                .order_by(
                    RepositoryVersion.created_at.desc(),
                    RepositoryVersion.id.desc(),
                )
            ).all()
        )
        if len(versions) <= keep_count:
            return []

        protected: set[uuid.UUID] = {row.id for row in versions[:keep_count]}
        protected.update(row.id for row in versions if row.is_baseline)
        latest_indexed = next(
            (row.id for row in versions if row.status == RepositoryVersionStatus.INDEXED),
            None,
        )
        if latest_indexed is not None:
            protected.add(latest_indexed)

        doomed = [row.id for row in versions if row.id not in protected]
        if not doomed:
            return []

        self._delete_ids(doomed)
        logger.info(
            "repository_versions_pruned",
            repository_id=str(repository_id),
            deleted=len(doomed),
            kept=len(protected),
        )
        return doomed

    def delete_version(self, version: RepositoryVersion) -> uuid.UUID:
        """Delete one snapshot and return its id (for Qdrant cleanup).

        Args:
            version: The snapshot to delete.

        Returns:
            The deleted version's id.

        """
        version_id = version.id
        self.delete(version)
        return version_id

    # ---------------------------------------------------------------- helpers --

    def _delete_ids(self, ids: Sequence[uuid.UUID]) -> None:
        """Bulk-delete versions by id, relying on database-level cascades."""
        self.db.execute(
            delete(RepositoryVersion)
            .where(RepositoryVersion.id.in_(list(ids)))
            .execution_options(synchronize_session=False)
        )
        self.db.flush()

    def _scope_to_org(
        self,
        stmt: Select[Any],
        organization_id: uuid.UUID | None,
    ) -> Select[Any]:
        """Join ``repositories`` and filter on the tenant when one is supplied."""
        if organization_id is None:
            return stmt
        return stmt.join(
            Repository,
            Repository.id == RepositoryVersion.repository_id,
        ).where(Repository.organization_id == organization_id)
