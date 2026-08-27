"""Qdrant-backed vector store for symbol-level code search.

One point per :class:`~codelens_analyzer.embeddings.chunking.CodeChunk`, with a payload
carrying ``organization_id``, ``repository_id``, ``repository_version_id``,
``commit_sha``, ``file_path``, ``qualified_name``, ``symbol_type`` and ``language``
(ADR-0010).

Two properties of this module matter more than the rest of it.

**Tenant isolation is enforced here, in code.** :meth:`QdrantStore.search` builds the
``organization_id`` filter itself and asserts it is present; a caller cannot forget it,
and there is no code path that queries across organisations (ADR-0014). SQL scoping
alone is not enough — a vector store that leaks another tenant's code into a prompt is
the same breach.

**It degrades to nothing, never to wrong.** Qdrant is optional at runtime: when it is
unreachable, every read returns empty and every write is a logged no-op, so retrieval
falls back to symbol and keyword search instead of failing the request
(build-contract §15). The one thing it refuses to do is write vectors of the wrong
width: if the collection already exists with a different vector size — the
384-vs-768 trap you hit the first time you switch to ``nomic-embed-text`` or
``text-embedding-004`` — :meth:`QdrantStore.ensure_collection` logs both sizes, tells the
operator to recreate the collection, and disables itself.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from app.core.config import settings
from app.core.errors import ValidationError
from app.core.logging import get_logger
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only
    from qdrant_client import QdrantClient

    from codelens_analyzer.embeddings.chunking import CodeChunk

__all__ = [
    "PAYLOAD_INDEX_FIELDS",
    "UPSERT_BATCH_SIZE",
    "QdrantStore",
    "VectorHit",
    "get_vector_store",
    "reset_vector_store_cache",
]

logger = get_logger(__name__)

#: Points per upsert request. Large enough to amortise the round trip, small enough that
#: a 20k-symbol repository does not build a 100 MB request body.
UPSERT_BATCH_SIZE: Final[int] = 256

#: Payload fields given a keyword index. Every one of these is used in a filter, and an
#: unindexed filter field turns a vector search into a full scan.
PAYLOAD_INDEX_FIELDS: Final[tuple[str, ...]] = (
    "organization_id",
    "repository_id",
    "repository_version_id",
    "language",
)

#: Distance metric. Cosine, because every embedder here L2-normalises its output.
_DISTANCE_NAME: Final[str] = "Cosine"


@dataclass(slots=True)
class VectorHit:
    """One search result from the vector store.

    Attributes:
        id: The Qdrant point id (a UUID string produced by
            :func:`~codelens_analyzer.embeddings.chunking.chunk_id`).
        score: Cosine similarity, higher is closer.
        file_path: Repository-relative path of the chunk.
        qualified_name: Symbol's qualified name, ``""`` for a file window.
        start_line: 1-based first line of the chunk.
        end_line: 1-based last line of the chunk.
        language: Analyzer language value.
        symbol_type: ``SymbolType`` value, or ``"module"`` for a file window.
        text: The chunk's source text.
        payload: The full stored payload, for callers that need more.
    """

    id: str
    score: float
    file_path: str
    qualified_name: str
    start_line: int
    end_line: int
    language: str
    symbol_type: str
    text: str
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def citation(self) -> str:
        """``path:start-end``, the form used in prompts and published comments."""
        if self.start_line and self.end_line and self.end_line != self.start_line:
            return f"{self.file_path}:{self.start_line}-{self.end_line}"
        if self.start_line:
            return f"{self.file_path}:{self.start_line}"
        return self.file_path


def _models() -> Any:
    """Import ``qdrant_client.models`` lazily.

    Raises:
        RuntimeError: ``qdrant-client`` is not installed.
    """
    try:
        from qdrant_client import models
    except ImportError as exc:  # pragma: no cover - qdrant-client is a pinned dependency
        raise RuntimeError("qdrant-client is not installed") from exc
    return models


def _as_str(value: Any) -> str:
    """Render an id (``UUID``, ``str`` or ``None``) as a payload string."""
    if value is None:
        return ""
    if isinstance(value, UUID):
        return str(value)
    return str(value)


def _batched(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    """Yield consecutive slices of ``items``.

    ``itertools.batched`` is 3.12+ and this code must also run on 3.11
    (build-contract §0).
    """
    step = max(1, size)
    for start in range(0, len(items), step):
        yield items[start : start + step]


class QdrantStore:
    """A thin, defensive wrapper over ``qdrant_client`` for one collection.

    Args:
        client: An existing client; ``None`` resolves the shared one from
            ``app.core.deps.get_qdrant_client`` (which returns ``None`` when Qdrant is
            not configured).
        collection: Collection name; ``None`` uses ``settings.qdrant_collection``.
    """

    def __init__(
        self,
        client: QdrantClient | None = None,
        collection: str | None = None,
    ) -> None:
        if client is None:
            from app.core.deps import get_qdrant_client

            client = get_qdrant_client()
        self._client = client
        self.collection = collection or settings.qdrant_collection
        self._disabled = False
        self._ensured_dimension: int | None = None

    # ------------------------------------------------------------------ properties ---

    @property
    def available(self) -> bool:
        """Whether writes and searches will be attempted.

        ``False`` when Qdrant is not configured, the client could not be built, or the
        store disabled itself over a vector-size mismatch.
        """
        return self._client is not None and not self._disabled

    @property
    def client(self) -> QdrantClient | None:
        """The underlying client, or ``None`` when unavailable."""
        return self._client

    @property
    def disabled_reason(self) -> str | None:
        """Why the store is unusable, or ``None`` when it is fine."""
        if self._client is None:
            return "qdrant_not_configured"
        if self._disabled:
            return "vector_size_mismatch"
        return None

    # ------------------------------------------------------------------ collection ---

    def ensure_collection(self, dimension: int) -> bool:
        """Create the collection if missing, or verify its width if it exists.

        A Qdrant collection's vector size is immutable. If the existing collection was
        created at a different width — the classic failure when moving between a 384-dim
        MiniLM and a 768-dim ``nomic-embed-text`` / ``text-embedding-004`` — this logs
        both sizes and sets the store to disabled rather than upserting vectors that
        would be silently rejected or, worse, corrupt the index (build-contract §15).

        Args:
            dimension: The width of the vectors that will be written, taken from
                ``Embedder.dimension`` (the model's real width, not the configured one).

        Returns:
            ``True`` when the collection is ready to receive vectors of ``dimension``.
        """
        if self._client is None:
            logger.info("qdrant_disabled", operation="ensure_collection", reason="not_configured")
            return False
        if self._disabled:
            return False
        if self._ensured_dimension == dimension:
            return True

        try:
            models = _models()
            if not self._client.collection_exists(self.collection):
                self._client.create_collection(
                    collection_name=self.collection,
                    vectors_config=models.VectorParams(
                        size=dimension,
                        distance=models.Distance.COSINE,
                    ),
                )
                logger.info(
                    "qdrant_collection_created",
                    collection=self.collection,
                    dimension=dimension,
                    distance=_DISTANCE_NAME,
                )
            else:
                existing = self._existing_dimension()
                if existing is not None and existing != dimension:
                    self._disabled = True
                    logger.error(
                        "qdrant_vector_size_mismatch",
                        collection=self.collection,
                        existing_dimension=existing,
                        configured_dimension=dimension,
                        action=(
                            f"Collection {self.collection!r} stores {existing}-dimensional "
                            f"vectors but the embedder produces {dimension}. A collection's "
                            "vector size cannot be changed. Recreate it (delete the "
                            "collection and re-index) or switch back to an embedding model "
                            f"of width {existing}. Vector search is disabled until then."
                        ),
                    )
                    return False
            self._create_payload_indexes()
        except Exception as exc:
            logger.warning(
                "qdrant_ensure_collection_failed",
                collection=self.collection,
                dimension=dimension,
                error=redact_secrets(str(exc))[:300],
            )
            return False

        self._ensured_dimension = dimension
        return True

    def _existing_dimension(self) -> int | None:
        """Read the vector width of the existing collection, if it can be determined."""
        if self._client is None:
            return None
        info = self._client.get_collection(self.collection)
        vectors = getattr(getattr(getattr(info, "config", None), "params", None), "vectors", None)
        size = getattr(vectors, "size", None)
        if isinstance(size, int):
            return size
        if isinstance(vectors, Mapping):
            # A named-vector collection: accept it only if every vector shares a width.
            sizes = {getattr(value, "size", None) for value in vectors.values()}
            sizes.discard(None)
            if len(sizes) == 1:
                only = sizes.pop()
                return int(only) if isinstance(only, int) else None
        return None

    def _create_payload_indexes(self) -> None:
        """Create the keyword payload indexes, tolerating ones that already exist."""
        if self._client is None:
            return
        models = _models()
        for field_name in PAYLOAD_INDEX_FIELDS:
            try:
                self._client.create_payload_index(
                    collection_name=self.collection,
                    field_name=field_name,
                    field_schema=models.PayloadSchemaType.KEYWORD,
                )
            except Exception as exc:
                # Re-creating an existing index is an error in Qdrant; that is expected
                # on every start after the first, so it stays at debug level.
                logger.debug(
                    "qdrant_payload_index_skipped",
                    collection=self.collection,
                    field=field_name,
                    error=redact_secrets(str(exc))[:200],
                )

    # ---------------------------------------------------------------------- writes ---

    def upsert(
        self,
        chunks: Sequence[CodeChunk],
        vectors: Sequence[Sequence[float]],
        *,
        organization_id: UUID | str,
        repository_id: UUID | str,
        repository_version_id: UUID | str,
        commit_sha: str,
    ) -> int:
        """Upsert one version's chunks, batching at :data:`UPSERT_BATCH_SIZE`.

        Point ids come from ``chunk.id``, which is a stable hash of
        ``file_path::qualified_name@start_line``, so re-indexing an unchanged symbol
        overwrites its vector in place instead of duplicating it.

        Args:
            chunks: The chunks being indexed.
            vectors: One vector per chunk, in the same order.
            organization_id: Owning organisation — written to every payload and required
                by every search (ADR-0014).
            repository_id: Owning repository.
            repository_version_id: The indexed version; the unit that
                :meth:`delete_version` drops.
            commit_sha: The commit the version points at, for provenance in citations.

        Returns:
            The number of points written; ``0`` when the store is unavailable.
        """
        if not self.available or not chunks:
            if chunks:
                logger.warning(
                    "qdrant_upsert_skipped",
                    reason=self.disabled_reason,
                    chunks=len(chunks),
                )
            return 0
        if len(vectors) != len(chunks):
            logger.error(
                "qdrant_upsert_length_mismatch",
                chunks=len(chunks),
                vectors=len(vectors),
            )
            return 0

        models = _models()
        organization = _as_str(organization_id)
        points = [
            models.PointStruct(
                id=chunk.id,
                vector=[float(value) for value in vector],
                payload={
                    "organization_id": organization,
                    "repository_id": _as_str(repository_id),
                    "repository_version_id": _as_str(repository_version_id),
                    "commit_sha": commit_sha,
                    "file_path": chunk.file_path,
                    "qualified_name": chunk.qualified_name,
                    "symbol_type": chunk.symbol_type,
                    "language": chunk.language,
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "kind": chunk.kind,
                    # The source text is written ONLY when settings.store_chunk_text is
                    # on. Off by default: see that setting for why. What stays is enough
                    # to find the code again -- file_path, commit_sha and the line range
                    # above -- so the retriever can re-read it on demand.
                    **({"text": chunk.text} if settings.store_chunk_text else {}),
                    "token_estimate": chunk.token_estimate,
                    "is_test": bool(chunk.metadata.get("is_test", False)),
                },
            )
            for chunk, vector in zip(chunks, vectors, strict=True)
        ]

        written = 0
        for batch in _batched(points, UPSERT_BATCH_SIZE):
            try:
                self._client.upsert(  # type: ignore[union-attr]
                    collection_name=self.collection,
                    points=list(batch),
                    wait=False,
                )
                written += len(batch)
            except Exception as exc:
                logger.warning(
                    "qdrant_upsert_failed",
                    collection=self.collection,
                    batch_size=len(batch),
                    written=written,
                    error=redact_secrets(str(exc))[:300],
                )
                break
        logger.info(
            "qdrant_upserted",
            collection=self.collection,
            points=written,
            repository_version_id=_as_str(repository_version_id),
        )
        return written

    # ---------------------------------------------------------------------- search ---

    def search(
        self,
        vector: Sequence[float],
        *,
        organization_id: UUID | str,
        repository_version_id: UUID | str,
        limit: int = 12,
        language: str | None = None,
        file_path: str | None = None,
        score_threshold: float | None = None,
    ) -> list[VectorHit]:
        """Search one repository version, scoped to one organisation.

        The ``organization_id`` filter is built here and asserted non-empty: tenant
        isolation is a property of this method, not a convention callers are trusted to
        follow (ADR-0014).

        Args:
            vector: The query embedding.
            organization_id: Required. The only organisation whose vectors may match.
            repository_version_id: The indexed version to search.
            limit: Maximum hits.
            language: Optional analyzer language filter.
            file_path: Optional exact ``file_path`` filter.
            score_threshold: Optional minimum cosine similarity.

        Returns:
            Hits ordered by descending score; ``[]`` when Qdrant is unavailable.

        Raises:
            AssertionError: ``organization_id`` is empty — a programming error that must
                fail loudly rather than return another tenant's code.
            ValidationError: Same condition, raised under ``python -O`` where
                assertions are stripped.
        """
        organization = _as_str(organization_id)
        # The assertion documents the invariant; the raise keeps enforcing it when
        # assertions are compiled out. A tenant filter is not allowed to be optional.
        assert organization, "organization_id is required for every vector search"
        if not organization:
            raise ValidationError("organization_id is required for every vector search")
        if not self.available:
            logger.debug("qdrant_search_skipped", reason=self.disabled_reason)
            return []
        if not vector:
            return []

        models = _models()
        conditions = [
            models.FieldCondition(
                key="organization_id",
                match=models.MatchValue(value=organization),
            ),
            models.FieldCondition(
                key="repository_version_id",
                match=models.MatchValue(value=_as_str(repository_version_id)),
            ),
        ]
        if language:
            conditions.append(
                models.FieldCondition(key="language", match=models.MatchValue(value=language))
            )
        if file_path:
            conditions.append(
                models.FieldCondition(key="file_path", match=models.MatchValue(value=file_path))
            )

        try:
            response = self._client.query_points(  # type: ignore[union-attr]
                collection_name=self.collection,
                query=[float(value) for value in vector],
                query_filter=models.Filter(must=conditions),
                limit=max(1, limit),
                with_payload=True,
                with_vectors=False,
                score_threshold=score_threshold,
            )
        except Exception as exc:
            logger.warning(
                "qdrant_search_failed",
                collection=self.collection,
                error=redact_secrets(str(exc))[:300],
            )
            return []

        points = getattr(response, "points", response) or []
        return [hit for hit in (_to_hit(point) for point in points) if hit is not None]

    # --------------------------------------------------------------------- deletes ---

    def delete_version(self, repository_version_id: UUID | str) -> bool:
        """Delete every point belonging to one indexed version.

        Args:
            repository_version_id: The version to drop.

        Returns:
            ``True`` when the delete was issued.
        """
        return self._delete_by("repository_version_id", _as_str(repository_version_id))

    def delete_repository(self, repository_id: UUID | str) -> bool:
        """Delete every point belonging to one repository, across all versions.

        Args:
            repository_id: The repository to drop.

        Returns:
            ``True`` when the delete was issued.
        """
        return self._delete_by("repository_id", _as_str(repository_id))

    def _delete_by(self, field_name: str, value: str) -> bool:
        """Issue a filtered delete, degrading to a logged no-op."""
        if not self.available or not value:
            logger.debug("qdrant_delete_skipped", reason=self.disabled_reason, field=field_name)
            return False
        models = _models()
        try:
            self._client.delete(  # type: ignore[union-attr]
                collection_name=self.collection,
                points_selector=models.FilterSelector(
                    filter=models.Filter(
                        must=[
                            models.FieldCondition(
                                key=field_name,
                                match=models.MatchValue(value=value),
                            )
                        ]
                    )
                ),
            )
        except Exception as exc:
            logger.warning(
                "qdrant_delete_failed",
                collection=self.collection,
                field=field_name,
                error=redact_secrets(str(exc))[:300],
            )
            return False
        logger.info("qdrant_deleted", collection=self.collection, field=field_name)
        return True

    # ---------------------------------------------------------------------- health ---

    def count(self, repository_version_id: UUID | str | None = None) -> int:
        """Count points, optionally within one version.

        Args:
            repository_version_id: Restrict the count to this version; ``None`` counts
                the whole collection.

        Returns:
            The point count, or ``0`` when the store is unavailable.
        """
        if not self.available:
            return 0
        models = _models()
        count_filter = None
        if repository_version_id is not None:
            count_filter = models.Filter(
                must=[
                    models.FieldCondition(
                        key="repository_version_id",
                        match=models.MatchValue(value=_as_str(repository_version_id)),
                    )
                ]
            )
        try:
            result = self._client.count(  # type: ignore[union-attr]
                collection_name=self.collection,
                count_filter=count_filter,
                exact=True,
            )
        except Exception as exc:
            logger.warning(
                "qdrant_count_failed",
                collection=self.collection,
                error=redact_secrets(str(exc))[:300],
            )
            return 0
        return int(getattr(result, "count", 0) or 0)

    def health(self) -> bool:
        """Whether Qdrant answers a metadata request right now. Never raises."""
        if self._client is None:
            return False
        try:
            self._client.get_collections()
        except Exception as exc:
            logger.warning("qdrant_health_check_failed", error=redact_secrets(str(exc))[:300])
            return False
        return True


def _to_hit(point: Any) -> VectorHit | None:
    """Convert a Qdrant scored point into a :class:`VectorHit`."""
    payload = getattr(point, "payload", None) or {}
    if not isinstance(payload, Mapping):
        return None
    try:
        return VectorHit(
            id=str(getattr(point, "id", "")),
            score=float(getattr(point, "score", 0.0) or 0.0),
            file_path=str(payload.get("file_path") or ""),
            qualified_name=str(payload.get("qualified_name") or ""),
            start_line=int(payload.get("start_line") or 0),
            end_line=int(payload.get("end_line") or 0),
            language=str(payload.get("language") or ""),
            symbol_type=str(payload.get("symbol_type") or ""),
            text=str(payload.get("text") or ""),
            payload=dict(payload),
        )
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        logger.debug("qdrant_hit_malformed", error=redact_secrets(str(exc))[:200])
        return None


_store: QdrantStore | None = None


def get_vector_store() -> QdrantStore:
    """Return the process-wide :class:`QdrantStore`.

    Cached so that the ``_disabled`` flag set by a vector-size mismatch is remembered
    for the life of the process instead of being re-discovered (and re-logged) per job.

    Returns:
        The shared store. Always a real object — check :attr:`QdrantStore.available`
        rather than expecting ``None``.
    """
    global _store
    if _store is None:
        _store = QdrantStore()
    return _store


def reset_vector_store_cache() -> None:
    """Drop the cached store (tests, configuration reload)."""
    global _store
    _store = None
