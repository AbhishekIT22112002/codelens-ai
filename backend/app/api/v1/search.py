"""Search over an indexed repository: lexical always, semantic when it is available.

Two endpoints, one response envelope (:class:`~app.schemas.search.SearchResponse`), and
one rule that matters more than either: **the response always says which search actually
ran.** ``mode`` is ``"keyword"`` for the lexical endpoint, and for the semantic endpoint it
is ``"hybrid"`` only when the vector leg genuinely contributed. If Qdrant or the embedding
provider is unavailable, ``POST /semantic-search`` still answers -- from symbol, path and
graph evidence -- and reports ``mode="keyword"`` so the client can tell the user that the
semantic index is cold instead of quietly serving worse results under a better name
(build-contract section 15, ADR-0010).

Why lexical is not merely a fallback
------------------------------------
Ask "where is ``calculate_draft``" and an embedding model returns ``compute_total`` and
``estimate_price``: semantically adjacent, all wrong. The user named an identifier, and an
identifier has an exact answer that a ranked ``LIKE`` finds in a millisecond. So the
Postgres-backed search is the always-available floor, and the hybrid retriever
(:class:`~app.services.ai.retrieval.HybridRetriever`) fuses it with vector search and a
one-hop graph expansion when the vector store is up.

Scores
------
``SearchHit.score`` is normalised to ``0..1`` **within one response**: the best hit scores
1.0 and the rest are relative to it. Raw reciprocal-rank-fusion scores are ~0.016 on a
scale nobody can interpret, and ``SemanticSearchRequest.min_score`` is declared ``0..1``,
so the two would not otherwise mean the same thing. Scores from two different responses
are not comparable.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Annotated, Final, Literal

from fastapi import APIRouter, Query

from app.api.deps import RepoDep, SessionDep
from app.api.v1.graph import require_read_version, resolve_read_version
from app.core.errors import CodeLensError, NotFoundError
from app.core.logging import get_logger
from app.models.enums import Language, RepositoryVersionStatus, SymbolType
from app.repositories import FileRepo, SymbolRepo, VersionRepo
from app.schemas.search import (
    SearchHit,
    SearchMode,
    SearchResponse,
    SemanticSearchRequest,
)
from app.services.ai.retrieval import HybridRetriever, extract_identifiers

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from app.models.file import File
    from app.models.repository import Repository
    from app.models.repository_version import RepositoryVersion
    from app.models.symbol import Symbol
    from app.services.ai.retrieval import RetrievedChunk

__all__ = ["MAX_SEARCH_RESULTS", "RANK_DECAY", "router"]

logger = get_logger(__name__)

router = APIRouter()

#: Hard ceiling on hits in one response, matching ``SearchQuery.limit``.
MAX_SEARCH_RESULTS: Final[int] = 100

#: Default hits per response, matching ``SearchQuery.limit`` / ``SemanticSearchRequest``.
DEFAULT_SEARCH_RESULTS: Final[int] = 20

#: Rank-decay constant used to turn "position in a ranked list" into a 0..1 score. 60 is
#: the reciprocal-rank-fusion constant the retriever uses, kept identical so a lexical and
#: a hybrid response decay at the same rate.
RANK_DECAY: Final[int] = 60

#: Relative weight of a symbol hit against a file hit when both kinds are merged. Symbol
#: hits win ties: people search for identifiers far more often than for paths.
_SYMBOL_WEIGHT: Final[float] = 1.0
_FILE_WEIGHT: Final[float] = 0.85

#: Candidates fetched per requested hit before the semantic post-filters run, so
#: ``symbol_types`` / ``path_prefix`` / ``min_score`` do not empty a small page.
_SEMANTIC_OVERSAMPLE: Final[int] = 3

#: Hard ceiling on chunks pulled from the retriever, whatever the oversample works out to.
_MAX_RETRIEVED_CHUNKS: Final[int] = 200

#: Longest snippet returned inline. Enough to recognise a match, short enough that a
#: hundred of them are not a megabyte.
_MAX_SNIPPET_CHARS: Final[int] = 400

#: Characters of context kept either side of a highlighted match.
_HIGHLIGHT_WINDOW: Final[int] = 40


# ======================================================================================
# Projection helpers
# ======================================================================================


def _file_path(symbol: Symbol) -> str:
    """Return the repository-relative path of the file declaring ``symbol``."""
    file = getattr(symbol, "file", None)
    return str(getattr(file, "path", "") or "")


def _rank_score(index: int, weight: float) -> float:
    """Turn a 0-based position in a ranked list into a ``0..1`` score.

    ``weight * DECAY / (DECAY + index)``: the best hit scores ``weight``, and the decay is
    gentle enough that the tenth hit is still worth showing.
    """
    return round(weight * RANK_DECAY / (RANK_DECAY + index), 6)


def _truncate(text: str | None, limit: int = _MAX_SNIPPET_CHARS) -> str | None:
    """Clip a snippet to ``limit`` characters, marking it when anything was dropped."""
    if not text:
        return None
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned or None
    return cleaned[:limit].rstrip() + "..."


def _highlights(term: str, *fields: str | None) -> list[str]:
    """Return one short fragment per field that contains ``term``, in field order.

    Purely presentational: the client emphasises these substrings. Matching is
    case-insensitive and the fragment keeps a little context either side so a hit inside
    a long qualified name or path is recognisable.
    """
    needle = term.strip().casefold()
    if not needle:
        return []
    fragments: list[str] = []
    for field in fields:
        if not field:
            continue
        haystack = str(field)
        position = haystack.casefold().find(needle)
        if position < 0:
            continue
        start = max(position - _HIGHLIGHT_WINDOW, 0)
        end = min(position + len(needle) + _HIGHLIGHT_WINDOW, len(haystack))
        fragment = haystack[start:end]
        if start > 0:
            fragment = "..." + fragment
        if end < len(haystack):
            fragment += "..."
        if fragment not in fragments:
            fragments.append(fragment)
    return fragments


def _symbol_hit(symbol: Symbol, index: int, term: str) -> SearchHit:
    """Project a ranked symbol row onto :class:`~app.schemas.search.SearchHit`."""
    path = _file_path(symbol)
    docstring = (symbol.docstring or "").strip().splitlines()
    return SearchHit(
        id=str(symbol.id),
        kind="symbol",
        name=str(symbol.name),
        qualified_name=str(symbol.qualified_name),
        file_path=path,
        language=symbol.language,
        symbol_type=symbol.type,
        symbol_id=symbol.id,
        start_line=int(symbol.start_line or 0) or None,
        end_line=int(symbol.end_line or 0) or None,
        score=_rank_score(index, _SYMBOL_WEIGHT),
        snippet=_truncate(symbol.signature or (docstring[0] if docstring else None)),
        highlights=_highlights(term, symbol.name, symbol.qualified_name),
    )


def _file_hit(file: File, index: int, term: str) -> SearchHit:
    """Project a ranked file row onto :class:`~app.schemas.search.SearchHit`."""
    path = str(file.path)
    return SearchHit(
        id=str(file.id),
        kind="file",
        name=path.rpartition("/")[2] or path,
        qualified_name=None,
        file_path=path,
        language=file.language,
        symbol_type=None,
        symbol_id=None,
        start_line=None,
        end_line=None,
        score=_rank_score(index, _FILE_WEIGHT),
        snippet=None,
        highlights=_highlights(term, path),
    )


def _chunk_hit(chunk: RetrievedChunk, score: float, term: str) -> SearchHit:
    """Project one retrieved chunk onto :class:`~app.schemas.search.SearchHit`.

    ``kind`` is ``"symbol"`` when the chunk resolved to a row in ``symbols`` (so the client
    can deep-link to the symbol page) and ``"chunk"`` when it is a bare window of a file
    that only the vector store knows about.
    """
    return SearchHit(
        id=chunk.node_id,
        kind="symbol" if chunk.symbol_id is not None else "chunk",
        name=chunk.display_name.rpartition(".")[2] or chunk.display_name,
        qualified_name=chunk.qualified_name or None,
        file_path=chunk.file_path,
        language=_coerce_language(chunk.language),
        symbol_type=_coerce_symbol_type(chunk.symbol_type),
        symbol_id=chunk.symbol_id,
        start_line=int(chunk.start_line or 0) or None,
        end_line=int(chunk.end_line or 0) or None,
        score=round(score, 6),
        snippet=_truncate(chunk.text or chunk.signature),
        highlights=_highlights(term, chunk.qualified_name, chunk.file_path),
    )


def _coerce_language(value: str | None) -> Language | None:
    """Coerce an analyzer language string into :class:`Language`, or ``None``."""
    try:
        return Language(str(value or "").strip().casefold())
    except ValueError:
        return None


def _coerce_symbol_type(value: str | None) -> SymbolType | None:
    """Coerce an analyzer symbol-kind string into :class:`SymbolType`, or ``None``."""
    try:
        return SymbolType(str(value or "").strip().casefold())
    except ValueError:
        return None


# ======================================================================================
# Lexical search
# ======================================================================================


def _rank_paths(paths: Sequence[str], term: str, limit: int) -> list[str]:
    """Rank repository-relative paths against a search term, best first.

    Ranked in Python over the snapshot's path list (two cheap column reads) rather than
    with a second ``LIKE`` query, so the ordering matches the symbol search's five-level
    ranking and the term never has to be escaped into SQL twice:

    0. the whole path matches exactly
    1. the file name matches exactly
    2. the file name starts with the term
    3. the path contains the term

    Ties break on the shorter path, then alphabetically, so ``api.py`` outranks
    ``legacy/vendor/api_compat_shim.py`` for ``"api"``.
    """
    needle = term.strip().casefold()
    if not needle:
        return []
    scored: list[tuple[int, int, str]] = []
    for path in paths:
        lowered = path.casefold()
        name = lowered.rpartition("/")[2]
        if lowered == needle:
            rank = 0
        elif name == needle:
            rank = 1
        elif name.startswith(needle):
            rank = 2
        elif needle in lowered:
            rank = 3
        else:
            continue
        scored.append((rank, len(path), path))
    scored.sort()
    return [path for _, _, path in scored[:limit]]


def _lexical_search(
    db: Session,
    version: RepositoryVersion,
    term: str,
    *,
    kind: Literal["symbol", "file"] | None,
    limit: int,
) -> tuple[list[SearchHit], int]:
    """Run the Postgres-backed search and return ``(hits, candidates_found)``.

    Args:
        db: Request-scoped session.
        version: The snapshot to search.
        term: The user's search term.
        kind: Restrict to symbols or to files; both when ``None``.
        limit: Maximum hits returned.

    Returns:
        The merged, score-ordered hits (at most ``limit``) and the number of candidates
        the two bounded searches found before that cut.
    """
    hits: list[SearchHit] = []
    candidates = 0

    if kind in (None, "symbol"):
        matches = SymbolRepo(db).search(version.id, term, limit=limit)
        candidates += len(matches)
        hits.extend(_symbol_hit(row, index, term) for index, row in enumerate(matches))

    if kind in (None, "file"):
        files = FileRepo(db)
        ranked = _rank_paths(list(files.paths(version.id)), term, limit)
        # ``for_paths`` returns rows ordered by path, so the ranking is re-applied here.
        by_path = {str(row.path): row for row in files.for_paths(version.id, ranked)}
        candidates += len(ranked)
        hits.extend(
            _file_hit(by_path[path], index, term)
            for index, path in enumerate(ranked)
            if path in by_path
        )

    hits.sort(key=lambda hit: (-hit.score, hit.file_path, hit.name))
    return hits[:limit], candidates


# ======================================================================================
# Routes
# ======================================================================================


@router.get(
    "/repositories/{repository_id}/search",
    response_model=SearchResponse,
    summary="Keyword search over symbols and files",
    responses={
        404: {"description": "Unknown repository."},
        403: {"description": "The account is deactivated."},
    },
)
def search_repository(
    repository: RepoDep,
    db: SessionDep,
    q: Annotated[
        str,
        Query(min_length=1, max_length=512, description="Search term."),
    ],
    kind: Annotated[
        Literal["symbol", "file"] | None,
        Query(description="Restrict to symbols or to files; both when omitted."),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=MAX_SEARCH_RESULTS, description="Maximum hits."),
    ] = DEFAULT_SEARCH_RESULTS,
) -> SearchResponse:
    """Search the latest indexed snapshot's symbols and file paths.

    Lexical, Postgres-backed and always available -- it needs neither Qdrant nor an
    embedding provider. Symbols are ranked exact -> exact qualified name -> name prefix ->
    qualified-name prefix -> substring; paths are ranked exact -> file name -> file-name
    prefix -> substring. `q` is always a bound parameter with `LIKE` metacharacters
    escaped; it is never interpolated into SQL.

    `total` is the number of candidates these bounded searches found, which is at most
    `limit` per kind -- it is not the number of matches that exist in the repository.
    `mode` is always `keyword`. A repository with no completed index returns no hits.

    Requires: any active member of the repository's organization.
    """
    started = time.perf_counter()
    version = resolve_read_version(db, repository)
    if version is None:
        return SearchResponse(items=[], total=0, took_ms=0, mode="keyword")

    hits, candidates = _lexical_search(db, version, q, kind=kind, limit=limit)
    took_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "search.keyword",
        repository_id=str(repository.id),
        repository_version_id=str(version.id),
        kind=kind or "any",
        hits=len(hits),
        took_ms=took_ms,
    )
    return SearchResponse(items=hits, total=candidates, took_ms=took_ms, mode="keyword")


@router.post(
    "/repositories/{repository_id}/semantic-search",
    response_model=SearchResponse,
    summary="Hybrid semantic search",
    responses={
        404: {"description": "Unknown repository, no index yet, or unknown `commit_sha`."},
        403: {"description": "The account is deactivated."},
    },
)
def semantic_search(
    repository: RepoDep,
    db: SessionDep,
    body: SemanticSearchRequest,
) -> SearchResponse:
    """Answer a natural-language question about the code with hybrid retrieval.

    Fuses three retrievers with reciprocal rank fusion (ADR-0010): exact symbol lookup,
    vector search over Qdrant, and a one-hop expansion through the dependency graph, so a
    hit can be relevant *structurally* as well as textually.

    **Degradation is visible, not silent.** When Qdrant or the embedding provider is
    unavailable the request still succeeds -- it falls back to symbol and graph evidence --
    and the response reports `mode: "keyword"` rather than `"hybrid"`. It never returns
    500 for a missing optional dependency.

    `language`, `symbol_types`, `path_prefix` and `min_score` filter the fused results;
    `min_score` is compared against the response-relative `0..1` score, where the best hit
    is always 1.0. `commit_sha` pins the search to one indexed snapshot; without it the
    repository's baseline (or, failing that, its latest indexed) snapshot is used.

    Requires: any active member of the repository's organization.
    """
    started = time.perf_counter()
    version = _resolve_search_version(db, repository, body.commit_sha)

    chunks: list[RetrievedChunk] = []
    used_vector = False
    fanout = min(max(body.limit * _SEMANTIC_OVERSAMPLE, body.limit), _MAX_RETRIEVED_CHUNKS)

    try:
        retriever = HybridRetriever(db)
        chunks = retriever.retrieve(
            body.query,
            organization_id=repository.organization_id,
            version=version,
            k=fanout,
            language=body.language.value if body.language else None,
        )
        used_vector = retriever.store.available and any(
            "vector" in chunk.strategies for chunk in chunks
        )
        if not retriever.store.available:
            logger.warning(
                "search.vector_store_unavailable",
                repository_id=str(repository.id),
                reason=retriever.store.disabled_reason,
            )
    except CodeLensError:
        # Tenancy and other domain errors are decisions, not outages: let them through.
        raise
    except Exception:  # noqa: BLE001 - degrade to lexical, never 500 (contract section 15)
        logger.warning(
            "search.retrieval_failed",
            repository_id=str(repository.id),
            repository_version_id=str(version.id),
            exc_info=True,
        )
        chunks = []

    hits = _filter_and_score(chunks, body)
    if not used_vector:
        hits = _add_path_evidence(db, version, body, hits)

    mode: SearchMode = "hybrid" if used_vector else "keyword"
    took_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "search.semantic",
        repository_id=str(repository.id),
        repository_version_id=str(version.id),
        mode=mode,
        retrieved=len(chunks),
        hits=len(hits),
        took_ms=took_ms,
    )
    return SearchResponse(items=hits, total=len(hits), took_ms=took_ms, mode=mode)


def _resolve_search_version(
    db: Session,
    repository: Repository,
    commit_sha: str | None,
) -> RepositoryVersion:
    """Resolve the snapshot a semantic search runs against.

    A ``commit_sha`` is looked up **inside this repository** and must have finished
    indexing, so a sha belonging to another tenant is absent rather than reachable.

    Raises:
        NotFoundError: 404 -- the repository has no index, or ``commit_sha`` names no
            indexed snapshot of it.
    """
    if not commit_sha:
        return require_read_version(db, repository)
    pinned = VersionRepo(db).get_by_sha(repository.id, commit_sha)
    if pinned is None or pinned.status != RepositoryVersionStatus.INDEXED:
        raise NotFoundError(
            "No indexed snapshot of this repository matches that commit.",
            details={"resource": "RepositoryVersion", "commit_sha": commit_sha},
        )
    return pinned


def _add_path_evidence(
    db: Session,
    version: RepositoryVersion,
    body: SemanticSearchRequest,
    hits: list[SearchHit],
) -> list[SearchHit]:
    """Fold file-path matches into a response whose vector leg did not run.

    The retriever already covers symbols lexically and expands them through the graph, so
    with Qdrant down the one kind of evidence genuinely missing is a **path** match: "where
    is the draft service" should still surface ``svc/draft.py`` even though no symbol is
    called "draft". The query is reduced to searchable identifiers first
    (:func:`~app.services.ai.retrieval.extract_identifiers`), because handing a whole
    English sentence to a substring matcher returns nothing.

    File hits are skipped entirely when the caller asked for specific ``symbol_types``: a
    file has no symbol type, so including it would violate the filter.

    Args:
        db: Request-scoped session.
        version: The snapshot being searched.
        body: The validated request, whose filters apply to these hits too.
        hits: The hits produced by the fused retrieval.

    Returns:
        The merged hits, best first, cut to ``body.limit``.
    """
    if body.symbol_types:
        return hits
    prefix = (body.path_prefix or "").strip().lstrip("/")
    known = {hit.file_path for hit in hits if hit.kind == "file"}
    merged = list(hits)

    for term in extract_identifiers(body.query) or [body.query]:
        extra, _ = _lexical_search(db, version, term, kind="file", limit=body.limit)
        for hit in extra:
            if hit.file_path in known:
                continue
            if prefix and not hit.file_path.startswith(prefix):
                continue
            if body.min_score is not None and hit.score < body.min_score:
                continue
            known.add(hit.file_path)
            merged.append(hit)

    merged.sort(key=lambda hit: (-hit.score, hit.file_path, hit.name))
    return merged[: body.limit]


def _filter_and_score(
    chunks: Sequence[RetrievedChunk],
    body: SemanticSearchRequest,
) -> list[SearchHit]:
    """Apply the request's filters to the fused chunks and normalise their scores.

    Fusion scores are reciprocal-rank sums on a scale with no external meaning, so they
    are rescaled against the best hit before ``min_score`` (declared ``0..1``) is applied.
    Filtering happens here rather than in the retriever because
    :meth:`~app.services.ai.retrieval.HybridRetriever.retrieve` only accepts a language
    filter -- see the note in the build report.
    """
    if not chunks:
        return []
    top = max((chunk.score for chunk in chunks), default=0.0)
    wanted_types = {value.value for value in (body.symbol_types or [])}
    prefix = (body.path_prefix or "").strip().lstrip("/")

    hits: list[SearchHit] = []
    for chunk in chunks:
        if wanted_types and chunk.symbol_type not in wanted_types:
            continue
        if prefix and not chunk.file_path.startswith(prefix):
            continue
        score = (chunk.score / top) if top > 0 else 0.0
        if body.min_score is not None and score < body.min_score:
            continue
        hits.append(_chunk_hit(chunk, score, body.query))
        if len(hits) >= body.limit:
            break
    return hits
