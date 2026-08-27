"""Turning a parsed repository into rows: files, symbols, relationships, metrics, vectors.

This is the expensive half of the product and the one that has to survive real repositories:
20 000 files, 200 000 symbols, half a million edges. Three decisions make that possible.

**Client-side ids (ADR-0015).** Every row's ``uuid4`` is generated here, *before* anything
is written, and kept in two maps -- ``path -> file id`` and ``graph node id -> symbol id``.
Nothing uses ``RETURNING``, nothing re-reads what it just inserted, and the whole graph can
therefore be written in five ``executemany`` passes instead of a round trip per row.

**One pass per entity, batched inserts, nothing built twice.** ``analyze_repository`` holds
the parse results; this module walks them once per table, hands each row list to a
repository's ``bulk_insert`` (which batches at 1 000 rows, comfortably inside PostgreSQL's
65 535-parameter statement limit), and drops the list before building the next one. Peak
memory is therefore one table's rows, not five.

**One transaction, in dependency order.** files -> symbols -> relationships ->
symbol_metrics -> file_metrics. Nothing here commits: the caller owns the transaction
(``session_scope`` in a worker), so a failure half way leaves no partially indexed snapshot
behind.

Two details worth knowing before reading further:

*Module and endpoint symbols are synthesised.* The analyzer's graph has file nodes
(``file::path``) and endpoint nodes, but ``relationships.source_symbol_id`` is ``NOT NULL``
-- an edge has to start at a symbol. So each file gets a ``SymbolType.MODULE`` row
(``qualified_name`` = its path) and each detected route an ``API_ENDPOINT`` row. Without
them every ``imports`` and ``defines`` edge would have to be dropped, and ``apis_affected``
could never be computed from SQL.

*Unresolved edges are stored, never dropped.* A call into ``requests`` or an import of a
package that is not in the repository is written with ``target_symbol_id = NULL`` and
``target_name`` set, so third-party coupling stays visible and a later, better-resolved
index can upgrade the row without re-parsing.

The vector index is best effort by design: Qdrant may be absent, misconfigured or the wrong
width, and none of those may fail an index that has already produced a complete graph
(build-contract section 15).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger
from app.core.metrics import PARSE_ERRORS
from app.models.enums import (
    Language,
    RelationshipType,
    RepositoryVersionStatus,
    SymbolType,
)
from app.repositories.file import FileRepo
from app.repositories.metrics import MetricsRepo
from app.repositories.relationship import RelationshipRepo
from app.repositories.repository import RepositoryRepo
from app.repositories.symbol import SymbolRepo
from app.repositories.version import VersionRepo
from app.services.analysis.ingestion import repo_limits
from codelens_analyzer import (
    analyze_repository,
    is_generated_path,
    is_vendored_path,
    node_id as make_node_id,
)
from codelens_analyzer.git.history import file_churn
from codelens_analyzer.graph.metrics import fan_in_out
from codelens_analyzer.graph.model import EDGE_TYPES
from codelens_analyzer.metrics.hotspots import rank_hotspots
from codelens_analyzer.models import (
    ParsedEndpoint,
    ParsedFile,
    ParsedSymbol,
    RepositoryAnalysis,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from sqlalchemy.orm import Session

    from app.models.repository_version import RepositoryVersion
    from codelens_analyzer.git.repo import GitRepo

__all__ = [
    "CHURN_WINDOWS",
    "PERSIST_STAGES",
    "SYNTHETIC_SYMBOL_TYPES",
    "IndexStats",
    "index_version",
    "is_synthetic_declaration",
    "module_qualified_name",
]

logger = get_logger(__name__)

#: Stages this module reports through ``progress`` after the analyzer's own pipeline.
PERSIST_STAGES: tuple[str, ...] = ("persist", "history", "embed")

#: Git-history windows mined for ``file_metrics``. Each is one ``git log --numstat`` pass.
CHURN_WINDOWS: tuple[int, ...] = (30, 90)

#: Types of symbol the analyzer produces, mapped onto the persisted enum. Anything the
#: parsers invent that is not in ``SymbolType`` is stored as a function rather than dropped.
_DEFAULT_SYMBOL_TYPE = SymbolType.FUNCTION

#: Edge type used when the graph carries a relationship the enum does not name.
_DEFAULT_RELATIONSHIP_TYPE = RelationshipType.USES

#: Prefix of an analyzer node id that refers to something outside the repository.
_EXTERNAL_PREFIX = "external::"

#: Prefix of an analyzer node id that refers to a file.
_FILE_PREFIX = "file::"

#: Edge types that express *containment* rather than dependency. They are excluded from
#: file-level fan-in/fan-out, exactly as ``codelens_analyzer.api`` excludes them from
#: per-symbol coupling: a file is not a "dependent" of the declarations it contains, and
#: counting them would make every file's fan-out equal its symbol count.
_CONTAINMENT_EDGE_TYPES: frozenset[str] = frozenset({"defines"})

#: Symbol types this module *invents* rather than parses. Anything reading the persisted
#: symbols back as if they were parse results has to drop them first -- see
#: :func:`is_synthetic_declaration`.
SYNTHETIC_SYMBOL_TYPES: frozenset[SymbolType] = frozenset(
    {SymbolType.MODULE, SymbolType.API_ENDPOINT}
)


# ======================================================================================
# Result
# ======================================================================================


@dataclass(slots=True)
class IndexStats:
    """Counters describing one indexing run.

    Mirrors :class:`codelens_analyzer.models.IndexStats` and extends it with what actually
    reached the database, so a caller can tell "the parser found 4 000 symbols" from
    "4 000 symbol rows were written".

    Attributes:
        files: ``files`` rows written.
        symbols: ``symbols`` rows written, including the synthesised module and endpoint
            rows (see the module docstring).
        declarations: Real declarations the parsers found, excluding the synthesised rows.
        relationships: ``relationships`` rows written.
        symbol_metrics: ``symbol_metrics`` rows written.
        file_metrics: ``file_metrics`` rows written.
        resolved_edges: Edges whose target is a symbol in this snapshot.
        unresolved_edges: Edges stored with ``target_symbol_id = NULL``.
        dropped_edges: Edges whose *source* could not be mapped to a symbol. Always zero in
            practice; counted so a regression in node mapping is visible rather than silent.
        files_skipped: Files the walk refused (too large, unsafe, not indexable).
        parse_errors: Files that produced at least one parse error.
        cycles: Dependency cycles found at index time.
        vectors: Vectors accepted by the vector store (``0`` when it is unavailable).
        duration_ms: Wall-clock duration of the whole run.
        errors: Human-readable, non-fatal problems, ready for ``repository_versions.error``
            when the operator needs to know the index is partial.
    """

    files: int = 0
    symbols: int = 0
    declarations: int = 0
    relationships: int = 0
    symbol_metrics: int = 0
    file_metrics: int = 0
    resolved_edges: int = 0
    unresolved_edges: int = 0
    dropped_edges: int = 0
    files_skipped: int = 0
    parse_errors: int = 0
    cycles: int = 0
    vectors: int = 0
    duration_ms: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def resolution_rate(self) -> float:
        """Fraction of edges resolved to a concrete symbol (``0.0`` when there are none)."""
        total = self.resolved_edges + self.unresolved_edges
        return self.resolved_edges / total if total else 0.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable summary for logs and job payloads."""
        return {
            "files": self.files,
            "symbols": self.symbols,
            "declarations": self.declarations,
            "relationships": self.relationships,
            "symbol_metrics": self.symbol_metrics,
            "file_metrics": self.file_metrics,
            "resolved_edges": self.resolved_edges,
            "unresolved_edges": self.unresolved_edges,
            "dropped_edges": self.dropped_edges,
            "resolution_rate": round(self.resolution_rate, 4),
            "files_skipped": self.files_skipped,
            "parse_errors": self.parse_errors,
            "cycles": self.cycles,
            "vectors": self.vectors,
            "duration_ms": self.duration_ms,
            "errors": list(self.errors[:20]),
        }


class _Progress:
    """Forwards analyzer progress and this module's own stages under one total.

    The analyzer reports ``(stage, done, total)`` against *its* pipeline. Persistence adds
    :data:`PERSIST_STAGES` on top, so both are rebased onto a single total here and the
    caller sees one monotonic 0..100 climb rather than two.
    """

    def __init__(self, callback: Callable[[str, int, int], None] | None) -> None:
        """Wrap an optional caller-supplied progress callback."""
        self._callback = callback
        self._analyzer_total = len(PERSIST_STAGES)
        self._done = 0

    def from_analyzer(self, stage: str, done: int, total: int) -> None:
        """Rebase one analyzer stage report onto the combined total."""
        self._analyzer_total = total
        self._done = done
        self._emit(stage, done, total + len(PERSIST_STAGES))

    def step(self, stage: str) -> None:
        """Report one persistence stage as complete."""
        self._done += 1
        self._emit(stage, self._done, self._analyzer_total + len(PERSIST_STAGES))

    def _emit(self, stage: str, done: int, total: int) -> None:
        """Call the wrapped callback, swallowing anything it raises."""
        if self._callback is None:
            return
        try:
            self._callback(stage, done, max(total, 1))
        except Exception:  # noqa: BLE001 - a progress callback must never fail an index
            logger.debug("indexer.progress_callback_failed", stage=stage, exc_info=True)


# ======================================================================================
# Row builders
# ======================================================================================


def module_qualified_name(path: str) -> str:
    """Return the qualified name of the synthesised module symbol for ``path``.

    The file's own path. That keeps the module row's node id
    (``"{path}::{path}"``) distinct from every declaration in it and stable across
    re-indexes, while :meth:`app.repositories.symbol.SymbolRepo.id_map` reconstructs it with
    the same rule any other symbol gets.
    """
    return path


def is_synthetic_declaration(file_path: str, symbol: Any) -> bool:
    """True when a persisted symbol was synthesised by the indexer, not found by a parser.

    Reading ``symbols`` rows back as :class:`~codelens_analyzer.models.ParsedFile` objects
    -- which is how a pull request reuses the baseline index (ADR-0016) -- yields the module
    and endpoint rows this module invents. Comparing those against a *fresh* parse, which
    has neither, makes every module look deleted and produces a page of false
    breaking-change findings. So every consumer of a reconstructed parse must filter with
    this predicate first.

    A real ``module`` declaration (a TypeScript ``namespace``) is deliberately kept: only a
    module symbol whose qualified name *is* its file path is one of ours.

    Args:
        file_path: The declaring file's repository-relative path.
        symbol: A :class:`~codelens_analyzer.models.ParsedSymbol` or a ``symbols`` row.

    Returns:
        True when the symbol should be dropped before comparing against a parse.
    """
    symbol_type = str(
        getattr(getattr(symbol, "symbol_type", None), "value", None)
        or getattr(symbol, "symbol_type", "")
        or getattr(getattr(symbol, "type", None), "value", "")
        or ""
    )
    if symbol_type == SymbolType.API_ENDPOINT.value:
        return True
    qualified_name = str(getattr(symbol, "qualified_name", "") or "")
    return symbol_type == SymbolType.MODULE.value and qualified_name == file_path


def _language(value: str) -> Language:
    """Coerce an analyzer language string onto :class:`~app.models.enums.Language`."""
    try:
        return Language(str(value).strip().casefold())
    except ValueError:
        return Language.UNKNOWN


def _symbol_type(value: str) -> SymbolType:
    """Coerce an analyzer symbol-type string onto :class:`~app.models.enums.SymbolType`."""
    try:
        return SymbolType(str(value).strip().casefold())
    except ValueError:
        logger.debug("indexer.unknown_symbol_type", value=str(value))
        return _DEFAULT_SYMBOL_TYPE


def _relationship_type(value: str) -> RelationshipType:
    """Coerce an analyzer edge type onto :class:`~app.models.enums.RelationshipType`."""
    try:
        return RelationshipType(str(value).strip().casefold())
    except ValueError:
        logger.debug("indexer.unknown_relationship_type", value=str(value))
        return _DEFAULT_RELATIONSHIP_TYPE


def _endpoint_name(endpoint: ParsedEndpoint) -> str:
    """Return the qualified name of an endpoint symbol (``"GET /users/{id}"``).

    Identical to the label ``codelens_analyzer.graph.builder`` gives its endpoint nodes, so
    the node id built from it matches the graph's and the edge mapping lines up.
    """
    return f"{(endpoint.method or 'ANY').upper()} {endpoint.path}"


def _file_row(parsed: ParsedFile, file_id: uuid.UUID) -> dict[str, Any]:
    """Build one ``files`` row from a parse result."""
    return {
        "id": file_id,
        "path": parsed.path,
        "language": _language(parsed.language),
        "content_hash": parsed.content_hash,
        "size_bytes": int(parsed.size_bytes),
        "loc": int(parsed.loc),
        "is_test": bool(parsed.is_test),
        "is_generated": bool(is_generated_path(parsed.path)),
        "is_vendored": bool(is_vendored_path(parsed.path)),
    }


def _module_row(parsed: ParsedFile, file_id: uuid.UUID, symbol_id: uuid.UUID) -> dict[str, Any]:
    """Build the synthesised ``MODULE`` symbol row that anchors a file's edges."""
    return {
        "id": symbol_id,
        "file_id": file_id,
        "name": parsed.path.rsplit("/", 1)[-1],
        "qualified_name": module_qualified_name(parsed.path),
        "type": SymbolType.MODULE,
        "language": _language(parsed.language),
        "signature": None,
        "start_line": 1,
        "end_line": max(int(parsed.loc), 1),
        "start_byte": 0,
        "end_byte": int(parsed.size_bytes),
        "is_exported": True,
        "is_test": bool(parsed.is_test),
        "body_fingerprint": parsed.content_hash,
    }


def _symbol_row(
    symbol: ParsedSymbol,
    parsed: ParsedFile,
    file_id: uuid.UUID,
    symbol_id: uuid.UUID,
) -> dict[str, Any]:
    """Build one ``symbols`` row from a parsed declaration."""
    return {
        "id": symbol_id,
        "file_id": file_id,
        "name": symbol.name,
        "qualified_name": symbol.qualified_name,
        "type": _symbol_type(symbol.symbol_type),
        "language": _language(symbol.language or parsed.language),
        "signature": symbol.signature,
        "start_line": int(symbol.span.start_line),
        "end_line": int(symbol.span.end_line),
        "start_byte": int(symbol.span.start_byte),
        "end_byte": int(symbol.span.end_byte),
        "docstring": symbol.docstring,
        "is_exported": bool(symbol.is_exported),
        "is_test": bool(symbol.is_test or parsed.is_test),
        "is_async": bool(symbol.is_async),
        "decorators": list(symbol.decorators),
        "parameters": list(symbol.parameters),
        "return_type": symbol.return_type,
        "body_fingerprint": symbol.body_fingerprint,
    }


def _endpoint_row(
    endpoint: ParsedEndpoint,
    parsed: ParsedFile,
    file_id: uuid.UUID,
    symbol_id: uuid.UUID,
) -> dict[str, Any]:
    """Build the synthesised ``API_ENDPOINT`` symbol row for one detected route."""
    label = _endpoint_name(endpoint)
    return {
        "id": symbol_id,
        "file_id": file_id,
        "name": label,
        "qualified_name": label,
        "type": SymbolType.API_ENDPOINT,
        "language": _language(parsed.language),
        "signature": label,
        "start_line": int(endpoint.line or 1),
        "end_line": int(endpoint.line or 1),
        "start_byte": 0,
        "end_byte": 0,
        "docstring": (
            f"{endpoint.framework} route handled by {endpoint.handler_qualified_name}"
            if endpoint.handler_qualified_name
            else f"{endpoint.framework} route"
        ),
        "is_exported": True,
        "is_test": bool(parsed.is_test),
        "decorators": [endpoint.framework] if endpoint.framework else [],
    }


def _build_entity_rows(
    files: Sequence[ParsedFile],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, uuid.UUID], dict[str, uuid.UUID]]:
    """Build every ``files`` and ``symbols`` row, plus the two id maps everything joins on.

    Returns:
        ``(file_rows, symbol_rows, file_ids, node_ids)`` where ``file_ids`` maps a
        repository-relative path to its file id, and ``node_ids`` maps an analyzer graph
        node id -- symbol, file or endpoint -- to the symbol id that represents it.
    """
    file_rows: list[dict[str, Any]] = []
    symbol_rows: list[dict[str, Any]] = []
    file_ids: dict[str, uuid.UUID] = {}
    node_ids: dict[str, uuid.UUID] = {}

    for parsed in files:
        if parsed.path in file_ids:
            logger.warning("indexer.duplicate_file_path", path=parsed.path)
            continue
        file_id = uuid.uuid4()
        file_ids[parsed.path] = file_id
        file_rows.append(_file_row(parsed, file_id))

        module_id = uuid.uuid4()
        node_ids[f"{_FILE_PREFIX}{parsed.path}"] = module_id
        symbol_rows.append(_module_row(parsed, file_id, module_id))

        # Declarations first, so a parent can be resolved from the same file's map. The
        # second pass is over this file's rows only, keyed by qualified name -- never over
        # the whole repository's row list, which would make this quadratic.
        local: dict[str, dict[str, Any]] = {}
        for symbol in parsed.symbols:
            key = make_node_id(parsed.path, symbol.qualified_name)
            if key in node_ids:
                # Two declarations sharing a qualified name in one file (a TypeScript
                # overload set). They share a graph node, so they must share a row.
                continue
            symbol_id = uuid.uuid4()
            node_ids[key] = symbol_id
            row = _symbol_row(symbol, parsed, file_id, symbol_id)
            local[symbol.qualified_name] = row
            symbol_rows.append(row)

        for symbol in parsed.symbols:
            parent = symbol.parent_qualified_name
            child_row = local.get(symbol.qualified_name)
            parent_row = local.get(parent) if parent else None
            if child_row is None or parent_row is None or child_row is parent_row:
                continue
            child_row["parent_symbol_id"] = parent_row["id"]

        for endpoint in parsed.endpoints:
            key = make_node_id(parsed.path, _endpoint_name(endpoint))
            if key in node_ids:
                continue
            endpoint_id = uuid.uuid4()
            node_ids[key] = endpoint_id
            symbol_rows.append(_endpoint_row(endpoint, parsed, file_id, endpoint_id))

    return file_rows, symbol_rows, file_ids, node_ids


def _file_of_node(node_id_: str) -> str:
    """Return the repository file a node id belongs to (``""`` for an external node)."""
    if node_id_.startswith(_EXTERNAL_PREFIX):
        return ""
    if node_id_.startswith(_FILE_PREFIX):
        return node_id_[len(_FILE_PREFIX) :]
    return node_id_.partition("::")[0]


def _build_edge_rows(
    analysis: RepositoryAnalysis,
    node_ids: Mapping[str, uuid.UUID],
    file_ids: Mapping[str, uuid.UUID],
    stats: IndexStats,
) -> list[dict[str, Any]]:
    """Build every ``relationships`` row from the dependency graph.

    An edge whose target is not a symbol in this snapshot -- a third-party import, an
    unresolved call -- is written with ``target_symbol_id = NULL`` and ``target_name`` set,
    never dropped: third-party coupling is part of the answer to "what does this depend on?"
    and a later index can upgrade the row in place.
    """
    graph = analysis.graph
    if graph is None:
        return []

    rows: list[dict[str, Any]] = []
    for edge in graph.edges():
        source_id = node_ids.get(edge.source)
        if source_id is None:
            stats.dropped_edges += 1
            continue

        target_id = node_ids.get(edge.target)
        attrs = edge.attrs or {}
        if target_id is not None:
            stats.resolved_edges += 1
            target_name = None
            target_module = None
        else:
            stats.unresolved_edges += 1
            fallback = edge.target
            if fallback.startswith(_EXTERNAL_PREFIX):
                fallback = fallback[len(_EXTERNAL_PREFIX) :]
            target_name = str(attrs.get("target_name") or attrs.get("callee") or fallback)[:255]
            module = attrs.get("target_module") or attrs.get("module")
            target_module = str(module)[:255] if module else None

        rows.append(
            {
                "id": uuid.uuid4(),
                "source_symbol_id": source_id,
                "target_symbol_id": target_id,
                "target_name": target_name,
                "target_module": target_module,
                "type": _relationship_type(edge.type),
                "confidence": float(edge.confidence),
                "source_file_id": file_ids.get(_file_of_node(edge.source)),
                "target_file_id": file_ids.get(_file_of_node(edge.target)),
                "line": edge.line,
            }
        )
    return rows


def _build_symbol_metric_rows(
    analysis: RepositoryAnalysis,
    node_ids: Mapping[str, uuid.UUID],
) -> list[dict[str, Any]]:
    """Build every ``symbol_metrics`` row from the analyzer's per-symbol measurements."""
    rows: list[dict[str, Any]] = []
    for key, metric in analysis.metrics.items():
        symbol_id = node_ids.get(key)
        if symbol_id is None:
            continue
        rows.append(
            {
                "symbol_id": symbol_id,
                "cyclomatic_complexity": int(metric.cyclomatic_complexity),
                "cognitive_complexity": int(metric.cognitive_complexity),
                "loc": int(metric.loc),
                "parameter_count": int(metric.parameter_count),
                "max_nesting_depth": int(metric.max_nesting_depth),
                "fan_in": int(metric.fan_in),
                "fan_out": int(metric.fan_out),
                "instability": float(metric.instability),
                "maintainability_index": float(metric.maintainability_index),
            }
        )
    return rows


# ======================================================================================
# File-level metrics
# ======================================================================================


def _mine_history(repo: GitRepo | None, stats: IndexStats) -> dict[int, dict[str, Any]]:
    """Mine per-file churn for each window in :data:`CHURN_WINDOWS`.

    History is a *bonus*, not a requirement: a shallow clone, a repository with no commits
    and a git that took too long all yield an empty mapping and a note on ``stats.errors``.
    The hotspot score then rests on complexity and centrality alone, which is still useful.
    """
    if repo is None:
        return {window: {} for window in CHURN_WINDOWS}
    windows: dict[int, dict[str, Any]] = {}
    for window in CHURN_WINDOWS:
        try:
            windows[window] = file_churn(repo, since_days=window)
        except Exception as exc:  # noqa: BLE001 - history must never fail an index
            logger.warning("indexer.churn_failed", window=window, exc_info=True)
            stats.errors.append(f"git history unavailable for the {window}-day window: {exc}")
            windows[window] = {}
    return windows


def _build_file_metric_rows(
    analysis: RepositoryAnalysis,
    file_ids: Mapping[str, uuid.UUID],
    churn_by_window: Mapping[int, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Build every ``file_metrics`` row: size, complexity, coupling, churn, hotspot score.

    File-level fan-in/fan-out is read off the graph's *file* nodes, which is the honest
    granularity for "how many other files depend on this one" -- summing symbol fan-in
    would count the same neighbour once per declaration.
    """
    graph = analysis.graph
    coupling: dict[str, tuple[int, int]] = {}
    if graph is not None:
        types = sorted(set(EDGE_TYPES) - _CONTAINMENT_EDGE_TYPES)
        for node_id_, pair in fan_in_out(graph, types).items():
            if node_id_.startswith(_FILE_PREFIX):
                coupling[node_id_[len(_FILE_PREFIX) :]] = pair

    complexity_by_file: dict[str, int] = {}
    for key, metric in analysis.metrics.items():
        path = key.partition("::")[0]
        complexity_by_file[path] = complexity_by_file.get(path, 0) + int(
            metric.cyclomatic_complexity
        )

    long_window = max(CHURN_WINDOWS)
    long_churn = churn_by_window.get(long_window, {})
    hotspots = _hotspot_scores(complexity_by_file, long_churn, coupling)

    rows: list[dict[str, Any]] = []
    for parsed in analysis.files:
        file_id = file_ids.get(parsed.path)
        if file_id is None:
            continue
        fan_in, fan_out = coupling.get(parsed.path, (0, 0))
        stats_by_window = {
            window: churn_by_window.get(window, {}).get(parsed.path) for window in CHURN_WINDOWS
        }
        long_stats = stats_by_window.get(long_window)
        rows.append(
            {
                "file_id": file_id,
                "loc": int(parsed.loc),
                "complexity": complexity_by_file.get(parsed.path, 0),
                "fan_in": int(fan_in),
                "fan_out": int(fan_out),
                "commit_count": _commits(long_stats),
                "churn_30d": _commits(stats_by_window.get(30)),
                "churn_90d": _commits(stats_by_window.get(90)),
                "author_count": int(getattr(long_stats, "author_count", 0) or 0),
                "last_modified_at": getattr(long_stats, "last_modified", None),
                "hotspot_score": float(hotspots.get(parsed.path, 0.0)),
            }
        )
    return rows


def _commits(entry: Any) -> int:
    """Read the commit count off a :class:`~codelens_analyzer.git.history.ChurnStats`."""
    return int(getattr(entry, "commits", 0) or 0)


def _hotspot_scores(
    complexity: Mapping[str, int],
    churn: Mapping[str, Any],
    coupling: Mapping[str, tuple[int, int]],
) -> dict[str, float]:
    """Rank every file by complexity x churn x centrality, returning ``path -> 0..100``."""
    if not complexity and not churn:
        return {}
    try:
        ranked = rank_hotspots(
            dict(complexity),
            {path: _commits(value) for path, value in churn.items()},
            {path: pair[0] for path, pair in coupling.items()},
            top=max(len(complexity), len(churn), 1),
        )
    except Exception:  # noqa: BLE001 - a missing hotspot score is not worth failing over
        logger.warning("indexer.hotspot_ranking_failed", exc_info=True)
        return {}
    return {entry.path: float(entry.score) for entry in ranked}


# ======================================================================================
# Vector index
# ======================================================================================


def _embed_and_upsert(
    db: Session,
    analysis: RepositoryAnalysis,
    version: RepositoryVersion,
    root: Path,
    stats: IndexStats,
) -> None:
    """Chunk, embed and upsert the snapshot into the vector store -- best effort.

    Delegates the whole RAG write path to
    :func:`app.services.ai.chunking.index_version_chunks`, handing it the parse results
    already in memory so nothing is read back out of the database. That function windows
    its own work and degrades on its own (no Qdrant, an unreachable embedder, a vector-width
    mismatch); this wrapper exists only to make sure none of it can reach the caller.

    A failure here is deliberately *not* fatal: an index that has produced a complete,
    queryable dependency graph has done its job, and semantic search degrades to symbol
    search (build-contract section 15). The reason lands on ``stats.errors`` so an operator
    can see it on the version row rather than guessing why search is empty.
    """
    try:
        from app.services.ai.chunking import index_version_chunks
    except Exception as exc:  # noqa: BLE001 - optional dependency surface
        stats.errors.append(f"vector index skipped: {exc}")
        logger.warning("indexer.embedding_unavailable", exc_info=True)
        return

    try:
        stats.vectors = index_version_chunks(
            db,
            version,
            root,
            parsed_files=analysis.files,
            organization_id=version.repository.organization_id,
        )
    except Exception as exc:  # noqa: BLE001 - the vector index is never load-bearing
        stats.errors.append(f"vector index skipped: {exc}")
        logger.warning("indexer.vector_index_failed", exc_info=True)


# ======================================================================================
# Entry point
# ======================================================================================


def index_version(
    db: Session,
    version: RepositoryVersion,
    root: Path | str,
    *,
    repo: GitRepo | None = None,
    progress: Callable[[str, int, int], None] | None = None,
    embed: bool = True,
    max_workers: int = 4,
) -> IndexStats:
    """Parse a checkout and write the whole snapshot: files, symbols, edges, metrics, vectors.

    The five table writes happen in dependency order inside the **caller's** transaction --
    nothing here commits -- so a failure part-way leaves no half-indexed snapshot. Rows are
    generated one table at a time with client-side ``uuid4`` keys (ADR-0015) and handed to
    the repositories' batched ``executemany`` inserts, so peak memory is one table's rows
    rather than the whole graph twice, and a 20 000-file / 200 000-symbol repository never
    issues a round trip per row.

    Args:
        db: An open session. The caller owns the transaction.
        version: The ``repository_versions`` row to fill in. Moved to ``INDEXING`` on entry
            and to ``INDEXED`` (or ``FAILED``) on the way out.
        root: The checkout to analyse, at ``version.commit_sha``.
        repo: The open clone, used only to mine git history for ``file_metrics``. Omit it
            and the churn columns stay at zero -- the index is still complete.
        progress: ``callback(stage, done, total)``, forwarded from the analyzer and extended
            with :data:`PERSIST_STAGES`. Anything it raises is logged and ignored.
        embed: Build the vector index. Turn it off for a fast structural re-index.
        max_workers: Size of the analyzer's parse thread pool.

    Returns:
        The :class:`IndexStats` for the run. Non-fatal problems -- unavailable git history,
        an absent vector store -- are reported in ``errors``, not raised.

    Raises:
        Exception: Only from the database writes themselves. A parse failure, a missing
            grammar, a hostile file and an unreachable Qdrant are all handled and recorded.
    """
    started = time.perf_counter()
    checkout = Path(root)
    reporter = _Progress(progress)
    stats = IndexStats()

    versions = VersionRepo(db)
    versions.mark(version, RepositoryVersionStatus.INDEXING)

    # Re-indexing a commit that was already indexed -- a retry, a cancel then retry, or
    # Analyze pressed twice -- reuses the same snapshot row, so anything the previous
    # attempt wrote has to go before this one inserts. Without it the first bulk_insert
    # dies on the (repository_version_id, path) unique constraint.
    versions.clear_index(version.id)

    analysis = analyze_repository(
        checkout,
        limits=repo_limits(),
        max_workers=max_workers,
        progress=reporter.from_analyzer,
    )
    stats.files_skipped = int(analysis.stats.files_skipped)
    stats.parse_errors = int(analysis.stats.parse_errors)
    stats.cycles = len(analysis.cycles)
    stats.errors.extend(analysis.errors[:50])
    for parsed in analysis.files:
        if parsed.parse_errors:
            PARSE_ERRORS.labels(language=str(parsed.language)).inc(len(parsed.parse_errors))

    # -- persist, in dependency order, one table at a time ------------------------------
    file_rows, symbol_rows, file_ids, node_ids = _build_entity_rows(analysis.files)
    stats.files = FileRepo(db).bulk_insert(version.id, file_rows)
    stats.symbols = SymbolRepo(db).bulk_insert(version.id, symbol_rows)
    stats.declarations = sum(len(parsed.symbols) for parsed in analysis.files)
    del file_rows, symbol_rows

    edge_rows = _build_edge_rows(analysis, node_ids, file_ids, stats)
    stats.relationships = RelationshipRepo(db).bulk_insert(version.id, edge_rows)
    del edge_rows

    metrics = MetricsRepo(db)
    symbol_metric_rows = _build_symbol_metric_rows(analysis, node_ids)
    stats.symbol_metrics = metrics.bulk_insert_symbol_metrics(symbol_metric_rows)
    del symbol_metric_rows
    reporter.step("persist")

    churn_by_window = _mine_history(repo, stats)
    file_metric_rows = _build_file_metric_rows(analysis, file_ids, churn_by_window)
    stats.file_metrics = metrics.bulk_insert_file_metrics(file_metric_rows)
    del file_metric_rows, churn_by_window
    reporter.step("history")

    # -- vector index: best effort, never fatal ----------------------------------------
    if embed:
        _embed_and_upsert(db, analysis, version, checkout, stats)
    reporter.step("embed")

    stats.duration_ms = max(0, int((time.perf_counter() - started) * 1000))

    versions.set_counts(version, stats.files, stats.symbols, stats.relationships)
    versions.mark(
        version,
        RepositoryVersionStatus.INDEXED,
        duration_ms=stats.duration_ms,
        error="; ".join(stats.errors[:5]) or None,
    )
    RepositoryRepo(db).set_last_indexed(
        version.repository,
        version.commit_sha,
        at=datetime.now(tz=UTC),
    )

    logger.info(
        "index.completed",
        repository_id=str(version.repository_id),
        repository_version_id=str(version.id),
        commit_sha=version.commit_sha[:12],
        **stats.to_dict(),
    )
    return stats
