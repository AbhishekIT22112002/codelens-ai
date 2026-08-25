"""Data access for :class:`~app.models.file.File` -- source files inside a snapshot.

Indexing a mid-sized repository writes 5k-20k file rows in one transaction, so
:meth:`FileRepo.bulk_insert` bypasses the ORM entirely and issues batched
``executemany`` inserts.  Primary keys are generated client-side (``uuid4``,
ADR-0015) so the caller can build the ``path -> file_id`` map *before* the insert
and wire up symbols in the same pass, with no ``RETURNING`` round-trip.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import func, insert, select

from app.core.logging import get_logger
from app.core.metrics import FILES_PROCESSED
from app.models.enums import Language
from app.models.file import File
from app.repositories.base import DEFAULT_BULK_CHUNK_SIZE, BaseRepo, chunked

__all__ = ["FileRepo"]

logger = get_logger(__name__)

#: Column defaults applied to every bulk-inserted file row.  Core inserts do not
#: run ORM-level defaults for keys that are simply absent from a dict, so they
#: are filled here rather than being left to the database.
_FILE_DEFAULTS: dict[str, Any] = {
    "content_hash": "",
    "size_bytes": 0,
    "loc": 0,
    "is_test": False,
    "is_generated": False,
    "is_vendored": False,
}


class FileRepo(BaseRepo[File]):
    """Data access for the files of a repository version."""

    model = File

    # ----------------------------------------------------------------- writes --

    def bulk_insert(
        self,
        version_id: uuid.UUID,
        rows: Sequence[Mapping[str, Any]],
        *,
        chunk_size: int = DEFAULT_BULK_CHUNK_SIZE,
    ) -> int:
        """Insert many file rows for one snapshot.

        Uses ``session.execute(insert(File), rows)`` -- SQLAlchemy's
        ``executemany`` path -- in batches of ``chunk_size``, which keeps each
        statement's parameter list well inside PostgreSQL's 65535-parameter
        ceiling while still amortising round-trips.

        Every row is normalised first: ``repository_version_id`` is forced to
        ``version_id`` (a caller can never smuggle rows into another snapshot),
        a client-side ``uuid4`` is assigned when absent, ``language`` is coerced
        to a :class:`~app.models.enums.Language` member, and missing optional
        columns get their documented defaults.

        Args:
            version_id: The snapshot these files belong to.
            rows: One mapping per file.  ``path`` is required; supply ``id``
                yourself when you have already built a ``path -> id`` map.
            chunk_size: Rows per ``executemany`` batch.

        Returns:
            The number of rows inserted.

        Raises:
            ValueError: If a row has no ``path``.

        """
        prepared = [self._prepare_row(version_id, row) for row in rows]
        if not prepared:
            return 0
        for batch in chunked(prepared, chunk_size):
            self.db.execute(insert(File), list(batch))
        self.db.flush()
        FILES_PROCESSED.inc(len(prepared))
        logger.debug(
            "files_bulk_inserted",
            repository_version_id=str(version_id),
            count=len(prepared),
        )
        return len(prepared)

    def _prepare_row(self, version_id: uuid.UUID, row: Mapping[str, Any]) -> dict[str, Any]:
        """Normalise one caller-supplied file mapping into an insertable row."""
        prepared = {**_FILE_DEFAULTS, **dict(row)}
        path = str(prepared.get("path") or "").strip()
        if not path:
            raise ValueError("every file row must carry a non-empty 'path'")
        prepared["path"] = path
        prepared["repository_version_id"] = version_id
        prepared.setdefault("id", uuid.uuid4())
        prepared["language"] = _coerce_language(prepared.get("language"))
        return prepared

    # ------------------------------------------------------------------ reads --

    def by_path(self, version_id: uuid.UUID, path: str) -> File | None:
        """Fetch one file of a snapshot by its repository-relative path.

        Args:
            version_id: The snapshot to look in.
            path: Repository-relative path with forward slashes.

        Returns:
            The file, or ``None``.

        """
        normalized = str(path or "").strip()
        if not normalized:
            return None
        stmt = (
            select(File)
            .where(File.repository_version_id == version_id, File.path == normalized)
            .limit(1)
        )
        return self.db.execute(stmt).scalars().first()

    def tree(self, version_id: uuid.UUID) -> list[File]:
        """Return every file of a snapshot, ordered by path.

        Path order is what the file-tree endpoint needs to fold rows into a
        nested ``FileTreeNode`` structure in a single pass.

        Args:
            version_id: The snapshot to list.

        Returns:
            The snapshot's files, sorted by path.

        """
        stmt = (
            select(File).where(File.repository_version_id == version_id).order_by(File.path.asc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def paths(self, version_id: uuid.UUID) -> dict[str, uuid.UUID]:
        """Return the snapshot's ``path -> file id`` map.

        This is the lookup the indexer uses to attach symbols to files and to
        resolve the ``source_file_id`` / ``target_file_id`` of a relationship.
        Only two columns are fetched, so it stays cheap even for a 20k-file
        repository.

        Args:
            version_id: The snapshot to map.

        Returns:
            ``{file_path: file_id}``.

        """
        rows = self.db.execute(
            select(File.path, File.id).where(File.repository_version_id == version_id)
        ).all()
        return {str(path): file_id for path, file_id in rows}

    def for_paths(self, version_id: uuid.UUID, paths: Iterable[str]) -> list[File]:
        """Return the files of a snapshot whose paths are in ``paths``.

        Args:
            version_id: The snapshot to look in.
            paths: Repository-relative paths.

        Returns:
            The matching files, ordered by path.  Empty when ``paths`` is empty.

        """
        wanted = [str(p).strip() for p in paths if str(p).strip()]
        if not wanted:
            return []
        stmt = (
            select(File)
            .where(File.repository_version_id == version_id, File.path.in_(wanted))
            .order_by(File.path.asc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def test_files(self, version_id: uuid.UUID) -> list[File]:
        """Return the snapshot's test files.

        ``is_test`` comes from ``codelens_analyzer.languages.is_test_path`` at
        index time; it is a *path and naming* heuristic, so treat the result as
        "files that look like tests", never as measured coverage (ADR-0013).

        Args:
            version_id: The snapshot to inspect.

        Returns:
            The files flagged as tests, ordered by path.

        """
        stmt = (
            select(File)
            .where(File.repository_version_id == version_id, File.is_test.is_(True))
            .order_by(File.path.asc())
        )
        return list(self.db.execute(stmt).scalars().all())

    def count_for_version(self, version_id: uuid.UUID) -> int:
        """Return how many files a snapshot holds.

        Args:
            version_id: The snapshot to count.

        Returns:
            The file count.

        """
        stmt = select(func.count(File.id)).where(File.repository_version_id == version_id)
        return int(self.db.execute(stmt).scalar_one() or 0)

    def total_loc(self, version_id: uuid.UUID) -> int:
        """Return the snapshot's total lines of code.

        Args:
            version_id: The snapshot to measure.

        Returns:
            The sum of ``files.loc``; ``0`` for an empty snapshot.

        """
        stmt = select(func.coalesce(func.sum(File.loc), 0)).where(
            File.repository_version_id == version_id
        )
        return int(self.db.execute(stmt).scalar_one() or 0)

    def language_breakdown(self, version_id: uuid.UUID) -> dict[str, int]:
        """Return ``{language value: file count}`` for a snapshot.

        Args:
            version_id: The snapshot to summarise.

        Returns:
            File counts keyed by the language's string value, most files first.

        """
        rows = self.db.execute(
            select(File.language, func.count(File.id))
            .where(File.repository_version_id == version_id)
            .group_by(File.language)
            .order_by(func.count(File.id).desc())
        ).all()
        return {str(getattr(lang, "value", lang)): int(count) for lang, count in rows}


def _coerce_language(value: Any) -> Language:
    """Coerce a language string, enum member or ``None`` into :class:`Language`.

    Bulk inserts skip the ORM, so an unrecognised string would otherwise reach
    the driver untranslated.  Anything unknown becomes ``Language.UNKNOWN``
    rather than failing an entire 20k-row batch over one odd file extension.
    """
    if isinstance(value, Language):
        return value
    if value is None:
        return Language.UNKNOWN
    try:
        return Language(str(value).strip().casefold())
    except ValueError:
        return Language.UNKNOWN
