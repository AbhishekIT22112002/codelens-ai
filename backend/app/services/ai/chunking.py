"""Turning an indexed repository version into embeddable chunks, and storing them.

The *chunking algorithm* lives in the analyzer
(:func:`codelens_analyzer.embeddings.chunking.chunk_symbols`) and is deliberately not
duplicated here: it is pure, dependency-free and unit-tested there. What the backend has
to add is everything the analyzer refuses to know about — where the clone is on disk, how
to read a file safely, which snapshot the chunks belong to, which tenant owns them, and
how to get vectors into Qdrant without holding a 20 000-symbol repository in memory
twice. That adaptation is this module, and nothing else.

Reading source out of the clone
-------------------------------
:class:`SourceLookup` is the injected ``source_lookup`` the analyzer asks for. It is the
only place in the RAG pipeline that touches the analysed repository's bytes, so the
safety rules are concentrated here:

* every path is resolved and checked to still be **inside** the clone root, so a symlink
  or a surviving ``..`` in a parsed path cannot read ``/etc/passwd`` into a prompt;
* files above ``settings.max_file_size_kb`` and files containing a NUL byte are skipped
  rather than embedded — a minified bundle or a checked-in binary produces a vector that
  is close to everything and useful for nothing;
* the file is **read**, never imported, executed or evaluated (ADR-0013).

Rebuilding parse results from the database
------------------------------------------
:func:`index_version_chunks` is called both by the indexer, which still has the
:class:`~codelens_analyzer.models.ParsedFile` objects in memory, and by a re-index of an
already-parsed snapshot, which does not. For the second case
:func:`parsed_files_from_db` projects the persisted ``files`` and ``symbols`` rows back
onto ``ParsedFile``/``ParsedSymbol``, so a version can be re-embedded (a new embedding
model, a recreated collection) without re-cloning and re-parsing the repository. The
projection carries only the fields chunking actually reads; it is not a general-purpose
reverse mapper.

Metrics
-------
Embedding latency is already observed per batch inside
:meth:`app.services.ai.embeddings.Embedder.embed`, so this module deliberately does *not*
observe it a second time — a duplicate observation would silently double every embedding
histogram. What it adds is a :data:`~app.core.metrics.WORKER_FAILURES` increment when an
indexing pass loses work, plus structured progress logs carrying the counts that a
cost or quality regression shows up in.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.core.config import settings
from app.core.logging import get_logger
from app.core.metrics import WORKER_FAILURES
from app.models.file import File
from app.models.symbol import Symbol
from app.repositories.file import FileRepo
from app.repositories.symbol import SymbolRepo
from app.services.ai.embeddings import Embedder, get_embedder
from app.services.ai.vector_store import QdrantStore, get_vector_store
from codelens_analyzer.embeddings.chunking import (
    DEFAULT_MAX_CHARS,
    CodeChunk,
    chunk_symbols,
)
from codelens_analyzer.models import ParsedFile, ParsedSymbol, SourceSpan
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.models.repository_version import RepositoryVersion

__all__ = [
    "CHUNK_OVERLAP_LINES",
    "EMBED_WINDOW_CHUNKS",
    "ChunkIndexResult",
    "SourceLookup",
    "build_source_lookup",
    "chunk_version",
    "chunks_for_version",
    "index_version_chunks",
    "parsed_files_from_db",
]

logger = get_logger(__name__)

#: Lines repeated between adjacent parts of a symbol too large for one chunk. Two lines
#: is enough to keep a statement that straddles the cut retrievable from either part
#: without meaningfully duplicating the corpus.
CHUNK_OVERLAP_LINES: int = 2

#: Chunks embedded and upserted per pass. The embedder batches internally at
#: ``settings.embedding_batch_size``; this is the coarser window that bounds how many
#: chunk texts and vectors are alive at once, so a monorepo indexes in bounded memory
#: instead of materialising every vector before the first write.
EMBED_WINDOW_CHUNKS: int = 512

#: A byte that never appears in decoded text and always appears in a binary blob.
_NUL: bytes = b"\x00"


# ======================================================================== results ===


@dataclass(slots=True)
class ChunkIndexResult:
    """What one embedding pass over a repository version actually did.

    Attributes:
        chunks: Chunks the analyzer produced for this version.
        embedded: Chunks that came back from the embedder with a vector.
        upserted: Points written to the vector store. ``0`` when Qdrant is unavailable —
            a degraded index, not a failure (build-contract §15).
        files: Distinct files that contributed at least one chunk.
        skipped_files: Files whose source was missing, oversized, binary or outside the
            clone root.
    """

    chunks: int = 0
    embedded: int = 0
    upserted: int = 0
    files: int = 0
    skipped_files: int = 0


# =================================================================== source access ===


@dataclass(slots=True)
class SourceLookup:
    """Reads repository-relative files out of a clone, safely.

    Callable, because that is the shape
    :func:`~codelens_analyzer.embeddings.chunking.chunk_symbols` expects. It never
    raises: a file it refuses to read costs that file's chunks and nothing else, and the
    reason is recorded in :attr:`skipped` for the caller to report.

    Attributes:
        root: Resolved clone directory. Nothing outside it is ever read.
        max_bytes: Size ceiling per file.
        skipped: Repository-relative paths that were not returned.
    """

    root: Path
    max_bytes: int
    skipped: list[str] = field(default_factory=list)

    def __call__(self, path: str) -> str | None:
        """Return the decoded text of ``path``, or ``None`` when it must not be embedded.

        Args:
            path: Repository-relative POSIX path, as the analyzer emits it.

        Returns:
            The file's text decoded as UTF-8 with replacement, or ``None``.
        """
        relative = str(path or "").strip().replace("\\", "/").lstrip("/")
        if not relative:
            return None
        try:
            candidate = (self.root / relative).resolve()
        except OSError:
            return self._skip(relative)

        # Containment is checked before anything else: a symlink inside the clone (or a
        # `..` that survived normalisation) must never read outside the repository.
        if candidate != self.root and self.root not in candidate.parents:
            logger.warning("chunking.path_escaped_clone", path=relative)
            return self._skip(relative)

        try:
            if not candidate.is_file():
                return self._skip(relative)
            if candidate.stat().st_size > self.max_bytes:
                logger.debug("chunking.file_too_large", path=relative, limit=self.max_bytes)
                return self._skip(relative)
            data = candidate.read_bytes()
        except OSError as exc:
            logger.debug(
                "chunking.file_unreadable",
                path=relative,
                error=redact_secrets(str(exc))[:200],
            )
            return self._skip(relative)

        if _NUL in data:
            logger.debug("chunking.binary_file_skipped", path=relative)
            return self._skip(relative)
        return data.decode("utf-8", "replace")

    def _skip(self, relative: str) -> str | None:
        """Record a skipped path and return what :meth:`__call__` must hand back.

        Typed as ``str | None`` — the return type of :meth:`__call__` — rather than
        ``None``, so the call sites can stay in the terse ``return self._skip(path)``
        form. The value is always ``None``; there is no source text for a skipped file.
        """
        self.skipped.append(relative)
        return None


def build_source_lookup(root: Path | str, *, max_bytes: int | None = None) -> SourceLookup:
    """Build the source reader for one clone.

    Args:
        root: The clone directory the version was indexed from.
        max_bytes: Size ceiling per file; ``None`` uses ``settings.max_file_size_kb``.

    Returns:
        A :class:`SourceLookup` ready to hand to the analyzer's chunker.
    """
    ceiling = int(max_bytes if max_bytes is not None else settings.max_file_size_kb * 1024)
    return SourceLookup(root=Path(root).resolve(), max_bytes=max(1, ceiling))


# ======================================================================== chunking ===


def chunk_version(
    parsed_files: Iterable[ParsedFile],
    source: Path | str | SourceLookup,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap_lines: int = CHUNK_OVERLAP_LINES,
) -> tuple[list[CodeChunk], SourceLookup]:
    """Chunk already-parsed files against the source in a clone.

    The path the indexer takes: it holds the parse results in memory, so nothing is read
    back out of the database.

    Args:
        parsed_files: Parse results for the version being indexed.
        source: The clone directory, or a :class:`SourceLookup` already built over it.
        max_chars: Character budget per chunk (roughly ``max_chars / 4`` tokens).
        overlap_lines: Lines repeated between adjacent parts of a split symbol.

    Returns:
        ``(chunks, lookup)`` — every chunk in file then start-line order, and the reader
        that produced them, whose :attr:`SourceLookup.skipped` lists what was unreadable.
    """
    lookup = source if isinstance(source, SourceLookup) else build_source_lookup(source)
    chunks = chunk_symbols(
        parsed_files,
        lookup,
        max_chars=max_chars,
        overlap_lines=overlap_lines,
        include_context_header=True,
    )
    logger.debug("chunking.chunked", chunks=len(chunks), skipped_files=len(lookup.skipped))
    return chunks, lookup


def parsed_files_from_db(db: Session, version: RepositoryVersion) -> list[ParsedFile]:
    """Project a version's persisted files and symbols back onto ``ParsedFile``.

    Only the attributes the chunker reads are reconstructed — path, language, test flag,
    LOC, and the declarations with their spans, signatures and docstrings. Imports, calls
    and endpoints stay empty because chunking never looks at them.

    Args:
        db: An open session.
        version: The indexed snapshot to project.

    Returns:
        One :class:`~codelens_analyzer.models.ParsedFile` per persisted file, ordered by
        path. Files with no symbols are included: they still produce ``file_window``
        chunks, which is how a config or a barrel module stays searchable.
    """
    files: list[File] = FileRepo(db).tree(version.id)
    if not files:
        return []

    symbols: list[Symbol] = list(
        db.execute(SymbolRepo(db).for_version(version.id)).scalars().unique().all()
    )
    by_file: dict[UUID, list[Symbol]] = {}
    for symbol in symbols:
        by_file.setdefault(symbol.file_id, []).append(symbol)

    # `symbol id -> qualified name`, so a method's `parent_qualified_name` is restored
    # without a second query. The chunker uses it for context headers and to cut a class
    # short at its first child.
    qualified_by_id: dict[UUID, str] = {symbol.id: symbol.qualified_name for symbol in symbols}

    projected: list[ParsedFile] = []
    for file in files:
        rows = sorted(
            by_file.get(file.id, ()),
            key=lambda row: (row.start_line, row.qualified_name),
        )
        projected.append(
            ParsedFile(
                path=file.path,
                language=_enum_value(file.language),
                content_hash=file.content_hash or "",
                size_bytes=int(file.size_bytes or 0),
                loc=int(file.loc or 0),
                is_test=bool(file.is_test),
                symbols=[_parsed_symbol(row, qualified_by_id) for row in rows],
            )
        )
    return projected


def _parsed_symbol(symbol: Symbol, qualified_by_id: dict[UUID, str]) -> ParsedSymbol:
    """Project one persisted symbol row onto the analyzer's dataclass."""
    parent = qualified_by_id.get(symbol.parent_symbol_id) if symbol.parent_symbol_id else None
    return ParsedSymbol(
        name=symbol.name,
        qualified_name=symbol.qualified_name,
        symbol_type=_enum_value(symbol.type),
        span=SourceSpan(
            start_line=int(symbol.start_line or 0),
            end_line=int(symbol.end_line or 0),
            start_byte=int(symbol.start_byte or 0),
            end_byte=int(symbol.end_byte or 0),
        ),
        language=_enum_value(symbol.language),
        signature=symbol.signature,
        parent_qualified_name=parent,
        docstring=symbol.docstring,
        decorators=[str(item) for item in (symbol.decorators or [])],
        parameters=[str(item) for item in (symbol.parameters or [])],
        return_type=symbol.return_type,
        is_exported=bool(symbol.is_exported),
        is_async=bool(symbol.is_async),
        is_test=bool(symbol.is_test),
        body_fingerprint=symbol.body_fingerprint,
    )


def _enum_value(value: Any) -> str:
    """Return an enum member's value, or the plain string it already is."""
    return str(getattr(value, "value", value) or "unknown")


def chunks_for_version(
    db: Session,
    version: RepositoryVersion,
    root: Path | str,
    *,
    parsed_files: Sequence[ParsedFile] | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap_lines: int = CHUNK_OVERLAP_LINES,
) -> tuple[list[CodeChunk], SourceLookup]:
    """Produce the chunks of one repository version, from memory or from the database.

    Args:
        db: An open session, used only when ``parsed_files`` is not supplied.
        version: The snapshot being embedded.
        root: The clone directory holding the version's source.
        parsed_files: Parse results the caller already has. ``None`` reconstructs them
            with :func:`parsed_files_from_db`.
        max_chars: Character budget per chunk.
        overlap_lines: Lines repeated between adjacent parts of a split symbol.

    Returns:
        ``(chunks, lookup)``, as :func:`chunk_version`.
    """
    files = list(parsed_files) if parsed_files is not None else parsed_files_from_db(db, version)
    if not files:
        logger.info("chunking.no_files", repository_version_id=str(version.id))
        return [], build_source_lookup(root)
    return chunk_version(files, root, max_chars=max_chars, overlap_lines=overlap_lines)


# ======================================================================== indexing ===


def index_version_chunks(
    db: Session,
    version: RepositoryVersion,
    root: Path | str,
    embedder: Embedder | None = None,
    store: QdrantStore | None = None,
    *,
    parsed_files: Sequence[ParsedFile] | None = None,
    organization_id: UUID | None = None,
    progress: Callable[[int, int], None] | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> int:
    """Chunk, embed and upsert one repository version. The whole RAG write path.

    Work is done in windows of :data:`EMBED_WINDOW_CHUNKS`, so peak memory is bounded by
    the window rather than by the repository: a 20 000-symbol monorepo never holds more
    than a few hundred vectors at once.

    Degradation is total and by design (build-contract §15). No Qdrant means every upsert
    returns ``0`` and so does this function — semantic search is then empty and
    :class:`~app.services.ai.retrieval.HybridRetriever` falls back to symbol search. An
    unreachable embedding provider degrades to the hashing embedder one batch at a time
    inside :meth:`Embedder.embed`. Neither is allowed to fail the indexing job.

    Args:
        db: An open session, used only when ``parsed_files`` is not supplied.
        version: The snapshot to index; its files and symbols must already be persisted.
        root: The clone directory holding the version's source.
        embedder: Embedding provider; ``None`` uses
            :func:`~app.services.ai.embeddings.get_embedder`.
        store: Vector store; ``None`` uses
            :func:`~app.services.ai.vector_store.get_vector_store`.
        parsed_files: Parse results the caller already holds in memory.
        organization_id: Owning organisation (ADR-0014). ``None`` reads it from
            ``version.repository``, which costs one lazy load.
        progress: Called as ``progress(done, total)`` after every window, so a worker can
            publish a percentage without this module knowing that jobs exist.
        max_chars: Character budget per chunk.

    Returns:
        The number of points written to the vector store.
    """
    result = ChunkIndexResult()
    try:
        chunks, lookup = chunks_for_version(
            db,
            version,
            root,
            parsed_files=parsed_files,
            max_chars=max_chars,
        )
    except Exception as exc:  # noqa: BLE001 - an index without vectors still ships
        WORKER_FAILURES.labels(task="ai.index_version_chunks").inc()
        logger.error(
            "chunking.failed",
            repository_version_id=str(version.id),
            error=redact_secrets(str(exc))[:300],
            exc_info=True,
        )
        return 0

    result.chunks = len(chunks)
    result.files = len({chunk.file_path for chunk in chunks})
    result.skipped_files = len(lookup.skipped)
    if not chunks:
        _report(progress, 0, 0)
        logger.info(
            "chunking.nothing_to_index",
            repository_version_id=str(version.id),
            skipped_files=result.skipped_files,
        )
        return 0

    active_embedder = embedder or get_embedder()
    active_store = store or get_vector_store()
    if not active_store.ensure_collection(active_embedder.dimension):
        logger.warning(
            "chunking.vector_store_unavailable",
            repository_version_id=str(version.id),
            reason=active_store.disabled_reason,
            chunks=result.chunks,
        )
        _report(progress, result.chunks, result.chunks)
        return 0

    owner = organization_id if organization_id is not None else version.repository.organization_id

    done = 0
    for window in _windows(chunks, EMBED_WINDOW_CHUNKS):
        try:
            vectors = active_embedder.embed([chunk.embedding_text for chunk in window])
        except Exception as exc:  # noqa: BLE001 - one window must not lose the rest
            WORKER_FAILURES.labels(task="ai.index_version_chunks").inc()
            logger.error(
                "chunking.embed_window_failed",
                repository_version_id=str(version.id),
                window=len(window),
                error=redact_secrets(str(exc))[:300],
            )
            done += len(window)
            _report(progress, done, result.chunks)
            continue

        result.embedded += len(vectors)
        result.upserted += active_store.upsert(
            window,
            vectors,
            organization_id=owner,
            repository_id=version.repository_id,
            repository_version_id=version.id,
            commit_sha=version.commit_sha,
        )
        done += len(window)
        _report(progress, done, result.chunks)

    logger.info(
        "chunking.indexed",
        repository_version_id=str(version.id),
        commit_sha=str(version.commit_sha or "")[:12],
        chunks=result.chunks,
        embedded=result.embedded,
        upserted=result.upserted,
        files=result.files,
        skipped_files=result.skipped_files,
        dimension=active_embedder.dimension,
    )
    return result.upserted


def _windows(chunks: Sequence[CodeChunk], size: int) -> Iterator[Sequence[CodeChunk]]:
    """Yield ``chunks`` in windows of at most ``size``."""
    step = max(1, int(size))
    for start in range(0, len(chunks), step):
        yield chunks[start : start + step]


def _report(progress: Callable[[int, int], None] | None, done: int, total: int) -> None:
    """Invoke a caller's progress callback without letting it break the index."""
    if progress is None:
        return
    try:
        progress(done, total)
    except Exception:  # noqa: BLE001 - progress reporting is never load-bearing
        logger.debug("chunking.progress_callback_failed", done=done, total=total, exc_info=True)
