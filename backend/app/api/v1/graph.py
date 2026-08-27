"""Code-intelligence reads: the dependency graph, symbols, files and file content.

These are the endpoints behind the "explore this repository" half of the product. They
never enqueue work and never mutate anything -- every one of them reads a single indexed
snapshot (``repository_versions`` row) and projects it onto the schemas the dashboard
renders.

Edge direction -- the one fact everything here turns on
------------------------------------------------------
A dependency edge runs **from the dependent to the dependency**: caller -> callee,
importer -> imported, subclass -> superclass (``docs/architecture.md`` section 4.3). So:

* *"What breaks if I change X?"* is a walk over X's **predecessors** -- backwards along
  the edges -- and is served by :meth:`~app.repositories.relationship.RelationshipRepo.dependents`
  (``direction="in"`` below).
* *"What does X rely on?"* is a walk over X's **successors** -- forwards -- and is served
  by :meth:`~app.repositories.relationship.RelationshipRepo.dependencies`
  (``direction="out"``, which is what ``GET /repositories/{id}/dependencies`` fixes).

Getting that backwards silently inverts the product's headline answer, so the two
traversals are labelled at every call site below.

Node ids
--------
The id used all the way to the browser is the analyzer's:
``"{file_path}::{qualified_name}"`` for a symbol and ``"file::{file_path}"`` for a file
(:func:`app.repositories.symbol.symbol_node_id`). It is stable across re-indexes, which is
why the graph, impact and search responses all speak it rather than database UUIDs.

Bounds
------
Every traversal is bounded on depth (:data:`MAX_GRAPH_DEPTH`) and on distinct nodes
(:data:`MAX_GRAPH_NODES`), and a response that hit either bound sets ``truncated`` and
reports ``stats["total_nodes"]`` / ``stats["total_edges"]`` so the client can say
"showing 500 of 48,213" instead of drawing a partial graph as if it were the whole one.
An unbounded traversal of a large repository is a trivial denial of service against our
own API, and a silently partial graph is worse than no graph at all.
"""

from __future__ import annotations

import heapq
import uuid
from pathlib import Path as FilePath
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal

from fastapi import APIRouter, Path, Query
from sqlalchemy.orm import contains_eager

from app.api.deps import PaginationDep, RepoDep, SessionDep
from app.core.config import settings
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.core.pagination import paginate
from app.models.enums import RelationshipType, RepositoryVersionStatus, SymbolType
from app.models.file import File
from app.models.symbol import Symbol
from app.repositories import (
    MAX_TRAVERSAL_DEPTH,
    NODE_ID_SEPARATOR,
    FileRepo,
    MetricsRepo,
    RelationshipRepo,
    SymbolRepo,
    VersionRepo,
    symbol_node_id,
)
from app.repositories.symbol import MAX_SEARCH_LIMIT
from app.schemas.common import Page
from app.schemas.file import FileContent, FileTreeNode
from app.schemas.graph import GraphEdgeRead, GraphNodeRead, GraphQuery, GraphResponse
from app.schemas.symbol import (
    EndpointRead,
    SymbolDetail,
    SymbolMetricsRead,
    SymbolQuery,
    SymbolRead,
)
from app.services.analysis.impact import IMPACT_EDGE_TYPES

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from app.models.repository import Repository
    from app.models.repository_version import RepositoryVersion

__all__ = [
    "EDGE_FETCH_FACTOR",
    "FILE_NODE_PREFIX",
    "MAX_CYCLES",
    "MAX_GRAPH_DEPTH",
    "MAX_GRAPH_NODES",
    "build_file_tree",
    "read_repository_source",
    "resolve_read_version",
    "router",
    "safe_repository_path",
]

logger = get_logger(__name__)

router = APIRouter()

#: Hard ceiling on distinct nodes in one graph response, matching ``GraphQuery.limit``.
#: 5 000 nodes is already more than any layout engine renders usefully; it exists to stop
#: ``?limit=1000000`` from turning one request into a table scan plus a 200 MB payload.
MAX_GRAPH_NODES: Final[int] = 5000

#: Default node budget, matching ``GraphQuery.limit``.
DEFAULT_GRAPH_NODES: Final[int] = 500

#: Hard ceiling on traversal depth, matching ``GraphQuery.depth`` and the recursive CTE's
#: own :data:`~app.repositories.relationship.MAX_TRAVERSAL_DEPTH`.
MAX_GRAPH_DEPTH: Final[int] = MAX_TRAVERSAL_DEPTH

#: Default traversal depth, matching ``GraphQuery.depth``.
DEFAULT_GRAPH_DEPTH: Final[int] = 2

#: Default and maximum rows for the ranked symbol search, matching ``SymbolQuery.limit``
#: and the cap :meth:`~app.repositories.symbol.SymbolRepo.search` applies internally.
DEFAULT_SYMBOL_LIMIT: Final[int] = 100

#: Edges fetched per node budget. A node can carry many edges; this bounds the fan-out
#: without dropping the edges between the nodes we are actually returning.
EDGE_FETCH_FACTOR: Final[int] = 4

#: Cap on reported dependency cycles. Cycle enumeration is exponential in the worst case
#: and nobody reads more than a handful.
MAX_CYCLES: Final[int] = 25

#: Prefix of a file node's id (``"file::src/app.py"``), per ``docs/architecture.md`` 4.3.
FILE_NODE_PREFIX: Final[str] = "file"

#: Node ``type`` value used for file nodes; symbols use their ``SymbolType``.
FILE_NODE_TYPE: Final[str] = "file"

#: Longest ``?path=`` we will even look at, before the traversal guard runs.
MAX_PATH_LENGTH: Final[int] = 1024

#: Path segments that can never appear in a repository-relative path.
_UNSAFE_SEGMENTS: Final[frozenset[str]] = frozenset({"", ".", ".."})

#: Directory name the ingestion layer checks a repository out into, under
#: ``settings.clone_path / <repository id>``. Probed rather than imported because it is
#: private to ``app.services.analysis.ingestion``; the bare clone root is probed too, so a
#: layout change degrades to "source unavailable" instead of reading the wrong tree.
_CLONE_WORKTREE_CANDIDATES: Final[tuple[str, ...]] = ("repo", "")

#: Edge kinds a caller may ask for that make a symbol *depend on* another. ``DEFINES`` is
#: containment (module -> declaration), not dependency, so it is excluded by default --
#: including it would report a symbol's own module as one of its dependents.
DEFAULT_EDGE_TYPES: Final[tuple[RelationshipType, ...]] = IMPACT_EDGE_TYPES

#: Edge kinds that mean "the source symbol uses the target symbol", used to split a
#: symbol's one-hop neighbourhood into callers and callees.
CALLER_EDGE_TYPES: Final[tuple[RelationshipType, ...]] = (
    RelationshipType.CALLS,
    RelationshipType.USES,
    RelationshipType.IMPORTS,
    RelationshipType.EXTENDS,
    RelationshipType.IMPLEMENTS,
    RelationshipType.EXPOSES,
    RelationshipType.TESTS,
)


# ======================================================================================
# Query parameters
# ======================================================================================
#
# Declared one by one rather than by binding ``GraphQuery`` / ``SymbolQuery`` with
# ``Annotated[Model, Query()]``: FastAPI 0.115 only flattens a query-parameter model when
# it is the route's *sole* query field, so the moment a route also takes pagination the
# model silently collapses into one opaque parameter named after the argument. The
# schemas remain the canonical shape -- the handlers build a ``GraphQuery`` from these
# values and pass that down.

RootParam = Annotated[
    str | None,
    Query(
        max_length=1024,
        description=(
            "Node id (`path::Qualified.name`), qualified name, or bare name to expand "
            "from. Omit for the most connected slice of the whole graph."
        ),
    ),
]
DepthParam = Annotated[
    int,
    Query(ge=1, le=MAX_GRAPH_DEPTH, description="Maximum hops to follow from `root`."),
]
TypesParam = Annotated[
    list[RelationshipType] | None,
    Query(description="Restrict edges to these relationship types. Repeatable."),
]
NodeLimitParam = Annotated[
    int,
    Query(ge=1, le=MAX_GRAPH_NODES, description="Maximum number of symbol nodes."),
]
DirectionParam = Annotated[
    Literal["in", "out", "both"],
    Query(
        description=(
            "`in` = dependents (what breaks if `root` changes), `out` = dependencies "
            "(what `root` relies on), `both` = the neighbourhood."
        ),
    ),
]
IncludeFilesParam = Annotated[
    bool,
    Query(description="Add `file::path` nodes and their containment edges."),
]


# ======================================================================================
# Shared helpers
# ======================================================================================


def resolve_read_version(
    db: Session,
    repository: Repository,
    *,
    commit_sha: str | None = None,
) -> RepositoryVersion | None:
    """Return the indexed snapshot every code-intelligence read should be served from.

    Preference order:

    1. ``commit_sha`` when the caller pinned one -- but only if that version belongs to
       this repository and finished indexing.
    2. The repository's **baseline**: the latest indexed snapshot of its default branch.
       That is the "current truth" of the codebase; answering a graph question from an
       arbitrary feature branch's index would quietly describe somebody else's work.
    3. The latest indexed snapshot of any branch, so a repository whose default branch has
       never been indexed is still explorable.

    Args:
        db: Request-scoped session.
        repository: A repository already proven to belong to the caller's organization.
        commit_sha: Optional commit to pin the read to.

    Returns:
        The snapshot, or ``None`` when the repository has never been indexed. Callers
        decide whether that is an empty result (lists, graphs) or a 404 (single items).
    """
    versions = VersionRepo(db)
    if commit_sha:
        # ``get_by_sha`` is already scoped to the repository, so a sha belonging to
        # another repository is simply absent rather than reachable.
        pinned = versions.get_by_sha(repository.id, commit_sha)
        if pinned is not None and pinned.status == RepositoryVersionStatus.INDEXED:
            return pinned
        return None
    return versions.baseline(repository.id, organization_id=repository.organization_id) or (
        versions.latest_indexed(repository.id, organization_id=repository.organization_id)
    )


def require_read_version(db: Session, repository: Repository) -> RepositoryVersion:
    """Return the snapshot to read, or raise 404 when the repository has no index yet.

    Used by the endpoints that address a single item (``/files/content``,
    ``/symbols/{symbol_id}``); the list endpoints return an empty collection instead, which
    is a truer answer than an error for "this repository has not been analysed yet".

    Raises:
        NotFoundError: 404 ``repository_not_indexed`` -- connected, but never analysed.
    """
    version = resolve_read_version(db, repository)
    if version is None:
        raise NotFoundError(
            "This repository has not been indexed yet. Run POST /repositories/"
            f"{repository.id}/analyze first.",
            code="repository_not_indexed",
            details={"resource": "RepositoryVersion", "repository_id": str(repository.id)},
        )
    return version


def _symbol_read(symbol: Symbol) -> SymbolRead:
    """Project one symbol row onto :class:`~app.schemas.symbol.SymbolRead`.

    ``file_path`` is not a column on ``symbols``; it is attached here from the (eagerly
    loaded) file so the client never has to join two responses together.
    """
    path = _file_path(symbol)
    return SymbolRead.model_validate(symbol).model_copy(update={"file_path": path or None})


def _file_path(symbol: Symbol) -> str:
    """Return the repository-relative path of the file declaring ``symbol``."""
    file = getattr(symbol, "file", None)
    return str(getattr(file, "path", "") or "")


def _enum_value(value: Any) -> str:
    """Render an enum member (or a bare string) as its wire value."""
    return str(getattr(value, "value", value) or "")


def _graph_node(
    symbol: Symbol,
    node_id: str,
    *,
    depth: int,
    is_changed: bool = False,
    is_impacted: bool = False,
    fan_in: int = 0,
    fan_out: int = 0,
    complexity: int = 0,
    loc: int = 0,
) -> GraphNodeRead:
    """Project one symbol row onto the node shape the frontend renders."""
    return GraphNodeRead(
        id=node_id,
        label=str(symbol.name),
        qualified_name=str(symbol.qualified_name),
        type=_enum_value(symbol.type),
        file_path=_file_path(symbol),
        language=_enum_value(symbol.language),
        loc=loc,
        complexity=complexity,
        fan_in=fan_in,
        fan_out=fan_out,
        is_changed=is_changed,
        is_impacted=is_impacted,
        depth=depth,
    )


def _detect_cycles(
    nodes: Sequence[GraphNodeRead],
    edges: Sequence[GraphEdgeRead],
) -> list[list[str]]:
    """Find dependency cycles inside the returned sub-graph.

    Rebuilds the (bounded) slice in memory with the analyzer's graph engine rather than
    asking SQL, because cycle enumeration is a graph algorithm. The analyzer is imported
    lazily and every failure degrades to "no cycles reported": a cycle list is a
    nice-to-have on a graph view and must never be able to fail the request
    (build-contract section 15). Mirrors
    ``app.services.analysis.impact._cycles_in`` so the two views agree.
    """
    if not edges:
        return []
    try:
        from codelens_analyzer.graph.builder import build_graph_from_records
        from codelens_analyzer.graph.cycle_detection import find_cycles

        graph = build_graph_from_records(
            [node.model_dump(mode="json") for node in nodes],
            [edge.model_dump(mode="json") for edge in edges],
        )
        return [list(cycle) for cycle in find_cycles(graph, limit=MAX_CYCLES)]
    except Exception:  # noqa: BLE001 - never load-bearing; see the docstring
        logger.warning("graph.cycle_detection_failed", nodes=len(nodes), exc_info=True)
        return []


def _resolve_root_symbol(db: Session, version_id: uuid.UUID, root: str) -> Symbol | None:
    """Find the symbol a rooted traversal should start from.

    Accepts a full node id (``"services/draft.py::DraftService.calculate"``), a bare
    qualified name, or a plain name -- in that order of precision. Every lookup is scoped
    to ``version_id``, so an id belonging to another snapshot (or another tenant) simply
    resolves to nothing.
    """
    symbols = SymbolRepo(db)
    text = str(root or "").strip()
    if not text:
        return None
    if NODE_ID_SEPARATOR in text:
        exact = symbols.by_node_id(version_id, text)
        if exact is not None:
            return exact
        text = text.partition(NODE_ID_SEPARATOR)[2]
    matches = symbols.search(version_id, text, limit=1)
    return matches[0] if matches else None


# ======================================================================================
# Graph assembly
# ======================================================================================


def _graph_slice(
    db: Session,
    version: RepositoryVersion,
    query: GraphQuery,
    *,
    direction: Literal["in", "out", "both"],
) -> GraphResponse:
    """Build one bounded slice of a snapshot's dependency graph.

    Args:
        db: Request-scoped session.
        version: The indexed snapshot to read.
        query: Validated query parameters (root, depth, types, limit, include_files).
        direction: Overrides ``query.direction``. ``"in"`` walks **predecessors** (what
            breaks if the root changes), ``"out"`` walks **successors** (what the root
            relies on), ``"both"`` splits the node budget between them.

    Returns:
        A :class:`~app.schemas.graph.GraphResponse` whose ``truncated`` flag and ``stats``
        totals let the client report "showing N of M".
    """
    symbols = SymbolRepo(db)
    relationships = RelationshipRepo(db)

    node_limit = min(max(int(query.limit), 1), MAX_GRAPH_NODES)
    depth = min(max(int(query.depth), 1), MAX_GRAPH_DEPTH)
    edge_types = list(query.types) if query.types else list(DEFAULT_EDGE_TYPES)

    total_nodes = symbols.count_for_version(version.id)
    total_edges = relationships.count_for_version(version.id)

    seed_ids: list[uuid.UUID] = []
    depth_by_id: dict[uuid.UUID, int] = {}
    impacted_ids: set[uuid.UUID] = set()
    truncated = False
    max_depth_reached = 0

    if query.root:
        root = _resolve_root_symbol(db, version.id, query.root)
        if root is None:
            raise NotFoundError(
                "No symbol in this repository's index matches that graph root.",
                code="graph_root_not_found",
                details={"resource": "Symbol", "root": str(query.root)},
            )
        seed_ids = [root.id]
        depth_by_id[root.id] = 0

        # "both" splits the budget so one runaway direction cannot starve the other.
        per_direction = node_limit if direction != "both" else max(node_limit // 2, 1)

        if direction in ("in", "both"):
            # PREDECESSORS: walk *backwards* along dependent -> dependency edges. These
            # are the symbols that break when the root changes.
            reverse_rows = relationships.dependents(
                version.id,
                seed_ids,
                max_depth=depth,
                types=edge_types,
                limit=per_direction,
            )
            truncated = truncated or len(reverse_rows) >= per_direction
            for row in reverse_rows:
                impacted_ids.add(row.symbol_id)
                existing = depth_by_id.get(row.symbol_id)
                if existing is None or row.depth < existing:
                    depth_by_id[row.symbol_id] = int(row.depth)
                max_depth_reached = max(max_depth_reached, int(row.depth))

        if direction in ("out", "both"):
            # SUCCESSORS: walk *forwards*. These are the symbols the root relies on; they
            # are not "impacted" by a change to the root, so is_impacted stays False.
            forward_rows = relationships.dependencies(
                version.id,
                seed_ids,
                max_depth=depth,
                types=edge_types,
                limit=per_direction,
            )
            truncated = truncated or len(forward_rows) >= per_direction
            for row in forward_rows:
                existing = depth_by_id.get(row.symbol_id)
                if existing is None or row.depth < existing:
                    depth_by_id[row.symbol_id] = int(row.depth)
                max_depth_reached = max(max_depth_reached, int(row.depth))
    else:
        # No root: show the most connected part of the graph, which is the only slice of
        # a 50k-symbol repository worth drawing. Ranked by fan_in + fan_out from two
        # grouped aggregates rather than by loading every edge.
        degrees = relationships.fan_in_out(version.id)
        if degrees:
            ranked = heapq.nlargest(
                node_limit,
                degrees.items(),
                key=lambda item: (item[1][0] + item[1][1], item[1][0]),
            )
            seed_ids = [symbol_id for symbol_id, _ in ranked]
        else:
            # A snapshot with no edges at all still has symbols worth listing.
            stmt = symbols.for_version(version.id).order_by(Symbol.qualified_name.asc())
            seed_ids = [
                item.id for item in db.execute(stmt.limit(node_limit)).scalars().unique().all()
            ]
        depth_by_id = dict.fromkeys(seed_ids, 0)
        truncated = len(seed_ids) < total_nodes

    all_ids = list(dict.fromkeys([*seed_ids, *depth_by_id]))[:MAX_GRAPH_NODES]
    symbol_rows = symbols.by_ids(all_ids, version_id=version.id, with_file=True)
    by_id = {row.id: row for row in symbol_rows}
    metrics = MetricsRepo(db).by_symbol_id(all_ids)
    node_ids = {row.id: symbol_node_id(_file_path(row), row.qualified_name) for row in symbol_rows}

    seed_set = set(seed_ids)
    nodes: list[GraphNodeRead] = []
    for symbol_id in all_ids:
        symbol = by_id.get(symbol_id)
        if symbol is None:
            continue
        metric = metrics.get(symbol_id)
        nodes.append(
            _graph_node(
                symbol,
                node_ids[symbol_id],
                depth=depth_by_id.get(symbol_id, 0),
                is_changed=bool(query.root) and symbol_id in seed_set,
                is_impacted=symbol_id in impacted_ids,
                fan_in=int(getattr(metric, "fan_in", 0) or 0),
                fan_out=int(getattr(metric, "fan_out", 0) or 0),
                complexity=int(getattr(metric, "cyclomatic_complexity", 0) or 0),
                loc=int(getattr(metric, "loc", 0) or 0),
            )
        )

    edges = _edges_between(
        db,
        version.id,
        all_ids,
        node_ids,
        types=edge_types,
        limit=node_limit * EDGE_FETCH_FACTOR,
    )
    cycles = _detect_cycles(nodes, edges)

    file_nodes: list[GraphNodeRead] = []
    if query.include_files:
        file_nodes, containment = _file_nodes_for(symbol_rows, node_ids)
        nodes.extend(file_nodes)
        edges.extend(containment)

    stats: dict[str, int | float] = {
        "node_count": len(nodes),
        "edge_count": len(edges),
        "symbol_node_count": len(nodes) - len(file_nodes),
        "file_node_count": len(file_nodes),
        "max_depth": max_depth_reached,
        "cycle_count": len(cycles),
        "total_nodes": total_nodes,
        "total_edges": total_edges,
        "node_limit": node_limit,
        "depth_limit": depth,
        # Always present, so a client can tell "no index yet" from "an empty result".
        "indexed": 1,
    }
    logger.info(
        "graph.slice",
        repository_version_id=str(version.id),
        direction=direction,
        root=query.root,
        nodes=len(nodes),
        edges=len(edges),
        truncated=truncated,
    )
    return GraphResponse(
        nodes=nodes,
        edges=edges,
        stats=stats,
        truncated=truncated,
        cycles=cycles,
    )


def _edges_between(
    db: Session,
    version_id: uuid.UUID,
    symbol_ids: Sequence[uuid.UUID],
    node_ids: dict[uuid.UUID, str],
    *,
    types: Sequence[RelationshipType] | None,
    limit: int,
) -> list[GraphEdgeRead]:
    """Return the edges whose *both* endpoints are inside the returned node set.

    Edges leaving the slice are dropped rather than dangling: a renderer handed an edge to
    a node it never received draws a ghost, and an unresolved edge (``target_symbol_id IS
    NULL``, a third-party call) has no node to point at.
    """
    if not symbol_ids:
        return []
    rows = RelationshipRepo(db).direct_edges_for_symbols(
        version_id, symbol_ids, types=types, limit=limit
    )
    edges: list[GraphEdgeRead] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        source = node_ids.get(row.source_symbol_id)
        target = node_ids.get(row.target_symbol_id) if row.target_symbol_id else None
        if source is None or target is None:
            continue
        edge_type = _enum_value(row.type)
        key = (source, target, edge_type)
        if key in seen:
            continue
        seen.add(key)
        edges.append(
            GraphEdgeRead(
                id=f"{source}|{edge_type}|{target}",
                source=source,
                target=target,
                type=edge_type,
                confidence=float(row.confidence or 0.0),
                line=row.line,
            )
        )
    return edges


def _file_nodes_for(
    symbols: Sequence[Symbol],
    node_ids: dict[uuid.UUID, str],
) -> tuple[list[GraphNodeRead], list[GraphEdgeRead]]:
    """Build ``file::path`` nodes for the files declaring ``symbols``, plus their edges.

    The containment edge runs file -> symbol and is typed ``defines``, matching the
    analyzer's convention that ``DEFINES`` points from the module to the declaration
    inside it. File nodes are additional to the ``limit`` (which bounds *symbol* nodes)
    and are counted separately in ``stats["file_node_count"]``.
    """
    nodes: list[GraphNodeRead] = []
    edges: list[GraphEdgeRead] = []
    seen: set[str] = set()
    defines = RelationshipType.DEFINES.value
    for symbol in symbols:
        path = _file_path(symbol)
        symbol_node = node_ids.get(symbol.id)
        if not path or symbol_node is None:
            continue
        file_node_id = f"{FILE_NODE_PREFIX}{NODE_ID_SEPARATOR}{path}"
        if file_node_id not in seen:
            seen.add(file_node_id)
            nodes.append(
                GraphNodeRead(
                    id=file_node_id,
                    label=path.rpartition("/")[2] or path,
                    qualified_name=path,
                    type=FILE_NODE_TYPE,
                    file_path=path,
                    language=_enum_value(symbol.language),
                )
            )
        edges.append(
            GraphEdgeRead(
                id=f"{file_node_id}|{defines}|{symbol_node}",
                source=file_node_id,
                target=symbol_node,
                type=defines,
            )
        )
    return nodes, edges


# ======================================================================================
# File tree and file content
# ======================================================================================


def build_file_tree(files: Sequence[File]) -> list[FileTreeNode]:
    """Fold a flat, path-ordered list of files into the nested tree the explorer renders.

    Args:
        files: The snapshot's files, as returned by
            :meth:`~app.repositories.file.FileRepo.tree` (already ordered by path).

    Returns:
        The repository's roots. Directories carry ``children``; files carry ``language``,
        ``size_bytes`` and ``loc``. Siblings are sorted directories-first, then by name,
        so the tree is stable across requests.
    """
    roots: list[FileTreeNode] = []
    directories: dict[str, FileTreeNode] = {}

    def ensure_directory(path: str) -> FileTreeNode | None:
        """Return (creating if needed) the directory node for ``path``."""
        if not path:
            return None
        existing = directories.get(path)
        if existing is not None:
            return existing
        parent_path, _, name = path.rpartition("/")
        node = FileTreeNode(name=name or path, path=path, type="dir")
        directories[path] = node
        parent = ensure_directory(parent_path)
        (parent.children if parent is not None else roots).append(node)
        return node

    for file in files:
        path = str(file.path)
        parent_path, _, name = path.rpartition("/")
        leaf = FileTreeNode(
            name=name or path,
            path=path,
            type="file",
            language=file.language,
            size_bytes=int(file.size_bytes or 0),
            loc=int(file.loc or 0),
        )
        parent = ensure_directory(parent_path)
        (parent.children if parent is not None else roots).append(leaf)

    _sort_tree(roots)
    return roots


def _sort_tree(nodes: list[FileTreeNode]) -> None:
    """Sort every level of the tree in place: directories first, then by name."""
    nodes.sort(key=lambda node: (node.type != "dir", node.name.lower(), node.name))
    for node in nodes:
        if node.children:
            _sort_tree(node.children)


def safe_repository_path(raw: str) -> str:
    """Validate an untrusted ``?path=`` and return it in canonical repository form.

    ``?path=`` is attacker-controlled and is about to be used to read a file off the API
    container's filesystem, so it is rejected unless it is unambiguously a
    repository-relative POSIX path. Everything below is refused:

    * absolute paths (``/etc/passwd``), home-relative paths (``~/.ssh/id_rsa``) and
      Windows drive/UNC paths (``C:\\...``, ``\\\\host\\share``);
    * any ``..`` or ``.`` segment, and any empty segment (``a//b``), so no amount of
      nesting can climb out of the repository root;
    * NUL bytes and other control characters, which can truncate a path inside a
      C-level API;
    * anything longer than :data:`MAX_PATH_LENGTH`.

    Backslashes are normalised to forward slashes *before* the checks, so a Windows-style
    ``..\\..\\etc`` cannot slip past a ``/``-only test.

    This is only the first of two gates. The caller then looks the result up in the
    ``files`` table of *this* repository's snapshot, so even a path this function accepts
    is unreadable unless the indexer actually recorded it.

    Args:
        raw: The unvalidated query-string value.

    Returns:
        The canonical repository-relative path.

    Raises:
        NotFoundError: 404 -- the path is not a well-formed repository-relative path.
            404 rather than 403 deliberately: a rejected path and an unknown path must
            look identical, or the endpoint becomes an oracle for what exists on disk.
    """
    candidate = str(raw or "").strip().replace("\\", "/")
    reason: str | None = None

    if not candidate or len(candidate) > MAX_PATH_LENGTH:
        reason = "invalid_length"
    elif any(character < " " or character == "\x7f" for character in candidate):
        reason = "control_characters"
    elif candidate.startswith(("/", "~")):
        reason = "absolute_path"
    elif len(candidate) > 1 and candidate[1] == ":":
        reason = "drive_letter"
    elif any(segment in _UNSAFE_SEGMENTS for segment in candidate.split("/")):
        reason = "path_traversal"

    if reason is not None:
        logger.warning("graph.file_path_rejected", reason=reason, path=candidate[:200])
        raise NotFoundError(
            "File not found",
            details={"resource": "File", "path": str(raw)[:200], "reason": reason},
        )
    return candidate


def _local_clone_root(repository: Repository) -> FilePath | None:
    """Return the persistent clone of ``repository`` on this host, if there is one.

    The indexer keeps a clone under ``settings.clone_path / <repository id>`` and reuses
    it between analyses. Reading from it is free; this function never clones and never
    fetches, because a request must not be able to trigger a network operation of
    unbounded duration.
    """
    base = settings.clone_path / str(repository.id)
    for candidate in _CLONE_WORKTREE_CANDIDATES:
        root = base / candidate if candidate else base
        try:
            if (root / ".git").exists():
                return root
        except OSError:  # pragma: no cover - unreadable mount
            continue
    return None


def read_repository_source(
    repository: Repository,
    commit_sha: str,
    path: str,
    *,
    max_bytes: int,
) -> str | None:
    """Read one file of one revision, from the local clone or from GitHub.

    Source text is not stored in PostgreSQL -- only its hash is -- so it has to come from
    somewhere else. Two sources, in order:

    1. A local clone, when one happens to be on this host. Content comes out of the git
       object database at ``commit_sha`` rather than off the working tree, so the caller
       gets exactly the revision that was indexed even if something has moved ``HEAD``.
    2. Failing that, GitHub, through the App installation.

    The fallback is not a nicety. Clones no longer outlive the analysis that created
    them (``Settings.retain_clones``), so on a normal deployment there is usually no
    clone to read and this function would otherwise return ``None`` for every file --
    the code explorer would render "source unavailable" for a perfectly healthy
    repository. The API and the workers not sharing a volume has the same effect.

    Every failure mode returns ``None`` instead of raising: no clone on this host (the API
    and the workers may not share a volume), the commit not present locally, the analyzer
    package not importable, a blob over ``max_bytes``, or a git error. The endpoints above
    turn that into a degraded-but-honest response rather than a 500 (build-contract
    section 15).

    Args:
        repository: The repository to read from.
        commit_sha: Revision to read at.
        path: A path already validated by :func:`safe_repository_path`.
        max_bytes: Refuse blobs larger than this.

    Returns:
        The decoded file text, or ``None`` when it cannot be read here.
    """
    raw = _read_from_clone(repository, commit_sha, path, max_bytes=max_bytes)
    if raw is None:
        raw = _read_from_github(repository, commit_sha, path, max_bytes=max_bytes)
    if raw is None:
        return None
    return raw.decode("utf-8", "replace")


def _read_from_github(
    repository: Repository,
    commit_sha: str,
    path: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Fetch one file from GitHub, refusing anything over ``max_bytes``."""
    from app.services.ai.hydration import fetch_source

    raw = fetch_source(repository, path, ref=commit_sha or None)
    if raw is None:
        return None
    if len(raw) > max_bytes:
        logger.info(
            "graph.source_too_large",
            repository_id=str(repository.id),
            path=path,
            size_bytes=len(raw),
            max_bytes=max_bytes,
        )
        return None
    return raw


def _read_from_clone(
    repository: Repository,
    commit_sha: str,
    path: str,
    *,
    max_bytes: int,
) -> bytes | None:
    """Read one file out of a local clone, or ``None`` when there is not one here."""
    root = _local_clone_root(repository)
    if root is None:
        return None
    try:
        from codelens_analyzer.git.repo import GitError, GitRepo

        repo = GitRepo(root, secrets=(), owns_directory=False, validate=True)
        raw = repo.file_content(path, commit_sha or None, max_bytes=max_bytes)
    except ImportError:  # pragma: no cover - analyzer absent from the API image
        logger.warning("graph.analyzer_unavailable", repository_id=str(repository.id))
        return None
    except (GitError, OSError) as exc:
        logger.info(
            "graph.source_read_failed",
            repository_id=str(repository.id),
            path=path,
            error=str(exc)[:200],
        )
        return None
    return raw


# ======================================================================================
# Routes
# ======================================================================================


@router.get(
    "/repositories/{repository_id}/graph",
    response_model=GraphResponse,
    summary="Dependency graph slice",
    responses={
        404: {"description": "Unknown repository, or no symbol matches `root`."},
        403: {"description": "The account is deactivated."},
    },
)
def get_graph(
    repository: RepoDep,
    db: SessionDep,
    root: RootParam = None,
    depth: DepthParam = DEFAULT_GRAPH_DEPTH,
    types: TypesParam = None,
    limit: NodeLimitParam = DEFAULT_GRAPH_NODES,
    direction: DirectionParam = "both",
    include_files: IncludeFilesParam = False,
) -> GraphResponse:
    """Return a bounded slice of the repository's dependency graph.

    With `root`, the walk starts at that symbol (a node id, a qualified name, or a bare
    name) and follows `direction`: `in` = **dependents** (what breaks if the root
    changes -- a *reverse* walk, because edges run dependent -> dependency), `out` =
    **dependencies** (what the root relies on), `both` = the neighbourhood, splitting the
    node budget between the two directions.

    Without `root`, the response is the most connected slice of the whole graph, ranked by
    fan-in + fan-out -- the only view of a large repository that is worth drawing.

    `depth` (1-10) and `limit` (1-5000) are hard-bounded. When either bound cuts the
    traversal short, `truncated` is `true` and `stats.total_nodes` / `stats.total_edges`
    give the snapshot's real size, so the client can say "showing N of M" rather than
    presenting a partial graph as complete.

    Requires: any active member of the repository's organization.
    """
    query = GraphQuery(
        root=root,
        depth=depth,
        types=types,
        limit=limit,
        direction=direction,
        include_files=include_files,
    )
    version = resolve_read_version(db, repository)
    if version is None:
        return _empty_graph(repository)
    return _graph_slice(db, version, query, direction=query.direction)


@router.get(
    "/repositories/{repository_id}/dependencies",
    response_model=GraphResponse,
    summary="Forward dependency graph slice",
    responses={
        404: {"description": "Unknown repository, or no symbol matches `root`."},
        403: {"description": "The account is deactivated."},
    },
)
def get_dependencies(
    repository: RepoDep,
    db: SessionDep,
    root: RootParam = None,
    depth: DepthParam = DEFAULT_GRAPH_DEPTH,
    types: TypesParam = None,
    limit: NodeLimitParam = DEFAULT_GRAPH_NODES,
    include_files: IncludeFilesParam = False,
) -> GraphResponse:
    """Return the same graph shape, fixed to the **forward** (dependency) direction.

    Edges run from the dependent to the dependency, so a forward walk from `root` answers
    *"what does this rely on?"* -- the safe-to-refactor question. Use
    `GET /repositories/{repository_id}/graph?direction=in` for the mirror image,
    *"what breaks if I change this?"*.

    This endpoint takes no `direction`; every other parameter behaves exactly as it does
    on `/graph`.

    Requires: any active member of the repository's organization.
    """
    query = GraphQuery(
        root=root,
        depth=depth,
        types=types,
        limit=limit,
        direction="out",
        include_files=include_files,
    )
    version = resolve_read_version(db, repository)
    if version is None:
        return _empty_graph(repository)
    return _graph_slice(db, version, query, direction="out")


def _empty_graph(repository: Repository) -> GraphResponse:
    """Return the honest answer for a repository that has never been indexed."""
    logger.info("graph.not_indexed", repository_id=str(repository.id))
    return GraphResponse(
        stats={
            "node_count": 0,
            "edge_count": 0,
            "total_nodes": 0,
            "total_edges": 0,
            "indexed": 0,
        }
    )


@router.get(
    "/repositories/{repository_id}/symbols",
    response_model=Page[SymbolRead],
    summary="List or search the repository's symbols",
    responses={
        404: {"description": "Unknown repository."},
        403: {"description": "The account is deactivated."},
    },
)
def list_symbols(
    repository: RepoDep,
    db: SessionDep,
    pagination: PaginationDep,
    q: Annotated[
        str | None,
        Query(max_length=200, description="Case-insensitive name / qualified-name filter."),
    ] = None,
    type: Annotated[  # noqa: A002 - the contract fixes this query parameter's name
        SymbolType | None,
        Query(description="Restrict to one symbol kind."),
    ] = None,
    file: Annotated[
        str | None,
        Query(max_length=1024, description="Exact repository-relative file path."),
    ] = None,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=MAX_SEARCH_LIMIT,
            description="Size of the ranked candidate pool when `q` is given.",
        ),
    ] = DEFAULT_SYMBOL_LIMIT,
) -> Page[SymbolRead]:
    """List the symbols of the latest indexed snapshot, optionally filtered.

    `q` is a case-insensitive name filter, ranked exact -> prefix -> substring on both
    `name` and `qualified_name`. It is always passed as a bound parameter with `LIKE`
    metacharacters escaped -- never interpolated into SQL. When `q` is given, `total` is
    the size of the ranked candidate pool (at most `limit`, itself capped at 200 by the
    search); when it is omitted, `total` is the true number of matching symbols.

    `type` restricts to one `SymbolType`, `file` to one exact repository-relative path.
    A repository with no completed index returns an empty page rather than an error.

    Requires: any active member of the repository's organization.
    """
    query = SymbolQuery(q=q, type=type, file=file, limit=limit)
    version = resolve_read_version(db, repository)
    if version is None:
        return Page[SymbolRead].create([], 0, pagination.page, pagination.page_size)

    symbols = SymbolRepo(db)
    term = (query.q or "").strip()

    if term:
        # Ranked lexical search: the repository returns an ordered candidate pool, which
        # is then paged in memory because the ranking is not expressible as a stable
        # SQL ORDER BY across pages.
        matches = symbols.search(
            version.id,
            term,
            types=[query.type] if query.type else None,
            limit=min(int(query.limit), MAX_SEARCH_LIMIT),
            file_path=query.file,
        )
        start = pagination.offset
        page_items = matches[start : start + pagination.limit]
        return Page[SymbolRead].create(
            [_symbol_read(row) for row in page_items],
            len(matches),
            pagination.page,
            pagination.page_size,
        )

    statement = (
        symbols.for_version(version.id)
        .join(File, File.id == Symbol.file_id)
        .options(contains_eager(Symbol.file))
    )
    if query.type is not None:
        statement = statement.where(Symbol.type == query.type)
    if query.file:
        statement = statement.where(File.path == query.file.strip())
    statement = statement.order_by(
        File.path.asc(), Symbol.start_line.asc(), Symbol.qualified_name.asc()
    )

    rows, total = paginate(
        statement,
        pagination.page,
        pagination.page_size,
        session=db,
    )
    return Page[SymbolRead].create(
        [_symbol_read(row) for row in rows],
        total,
        pagination.page,
        pagination.page_size,
    )


@router.get(
    "/repositories/{repository_id}/files",
    response_model=list[FileTreeNode],
    summary="Repository file tree",
    responses={
        404: {"description": "Unknown repository."},
        403: {"description": "The account is deactivated."},
    },
)
def list_files(repository: RepoDep, db: SessionDep) -> list[FileTreeNode]:
    """Return the latest indexed snapshot's files as a nested tree.

    Directories carry `children`; files carry `language`, `size_bytes` and `loc`. Siblings
    are sorted directories-first then alphabetically. The tree is bounded by indexing, not
    by this endpoint: the indexer never records more than `MAX_FILES_PER_REPO` files.

    A repository with no completed index returns an empty list.

    Requires: any active member of the repository's organization.
    """
    version = resolve_read_version(db, repository)
    if version is None:
        return []
    return build_file_tree(FileRepo(db).tree(version.id))


@router.get(
    "/repositories/{repository_id}/files/content",
    response_model=FileContent,
    summary="Read one indexed file",
    responses={
        404: {
            "description": (
                "Unknown repository, no index yet, or `path` is not an indexed file of "
                "this repository (a malformed or traversing path answers identically)."
            )
        },
        403: {"description": "The account is deactivated."},
    },
)
def get_file_content(
    repository: RepoDep,
    db: SessionDep,
    path: Annotated[
        str,
        Query(
            min_length=1,
            max_length=MAX_PATH_LENGTH,
            description="Repository-relative POSIX path, e.g. `app/services/draft.py`.",
        ),
    ],
) -> FileContent:
    """Return one indexed file's source plus the symbols declared in it.

    `path` is untrusted input and passes two gates: it must be a well-formed
    repository-relative path (no absolute paths, no `..`, no drive letters, no control
    characters), and it must name a file the indexer actually recorded for **this**
    repository's snapshot. Anything else is a 404 -- identical for a malformed path and
    for one that simply does not exist, so the endpoint cannot be used to probe the
    container's filesystem.

    Source text lives in the clone, not in PostgreSQL. When this host has no clone of the
    repository (the API and the workers need not share a volume), the response still
    carries the file's metadata and symbols, with `content` empty and `truncated` set --
    a degraded but honest answer rather than a 500.

    `sha` is the file's content hash recorded at index time, not a git blob id.

    Requires: any active member of the repository's organization.
    """
    version = require_read_version(db, repository)
    safe_path = safe_repository_path(path)

    file = FileRepo(db).by_path(version.id, safe_path)
    if file is None:
        raise NotFoundError(
            "File not found",
            details={"resource": "File", "path": safe_path},
        )

    symbols = SymbolRepo(db).for_files(version.id, [safe_path])
    max_bytes = settings.max_file_size_bytes
    content: str | None = None
    truncated = False

    if int(file.size_bytes or 0) > max_bytes:
        # Refused before reading: the blob is larger than the configured ceiling, so it
        # is never pulled into the API process's memory.
        truncated = True
    else:
        content = read_repository_source(
            repository,
            str(version.commit_sha),
            safe_path,
            max_bytes=max_bytes,
        )
        if content is None:
            truncated = True

    return FileContent(
        path=file.path,
        language=file.language,
        content=content or "",
        sha=str(file.content_hash or ""),
        loc=int(file.loc or 0),
        symbols=[_symbol_read(row) for row in symbols],
        truncated=truncated,
    )


@router.get(
    "/repositories/{repository_id}/symbols/{symbol_id}",
    response_model=SymbolDetail,
    summary="Symbol detail with its neighbourhood",
    responses={
        404: {"description": "Unknown repository or symbol (or a symbol of another repository)."},
        403: {"description": "The account is deactivated."},
    },
)
def get_symbol(
    repository: RepoDep,
    db: SessionDep,
    symbol_id: Annotated[uuid.UUID, Path(description="Symbol id.")],
) -> SymbolDetail:
    """Return one symbol with its metrics, one-hop neighbourhood and source.

    `callers` are the symbols that use this one -- its **predecessors**, the things that
    break if its contract changes. `callees` and `imports` are what it uses. `endpoints`
    lists the HTTP routes among the callers (plus the symbol itself when it is a route),
    and `tests` the test symbols that cover it, either through an explicit `tests` edge or
    because a caller lives in test code.

    The symbol id is verified to belong to a snapshot of **this** repository, so an id
    from another organization resolves to 404 exactly like an id that does not exist.

    `source` is read from the local clone and is `null` when this host has no clone --
    every other field is still populated.

    Requires: any active member of the repository's organization.
    """
    symbol = SymbolRepo(db).get_with_file(symbol_id)
    # Tenancy: there is no ``get_symbol_for_user`` dependency, so the id from the URL is
    # scoped here -- through the already tenant-proven repository, never against the raw
    # id. A symbol of another organization is reported absent, not forbidden (ADR-0014).
    if symbol is None or getattr(symbol.version, "repository_id", None) != repository.id:
        raise NotFoundError(
            "Symbol not found",
            details={"resource": "Symbol", "id": str(symbol_id)},
        )

    version_id = symbol.repository_version_id
    edges = RelationshipRepo(db).direct_edges_for_symbols(
        version_id, [symbol.id], types=list(CALLER_EDGE_TYPES), limit=MAX_GRAPH_NODES
    )

    caller_ids: list[uuid.UUID] = []
    callee_ids: list[uuid.UUID] = []
    import_ids: list[uuid.UUID] = []
    test_edge_ids: set[uuid.UUID] = set()
    for edge in edges:
        if edge.target_symbol_id == symbol.id and edge.source_symbol_id != symbol.id:
            caller_ids.append(edge.source_symbol_id)
            if edge.type == RelationshipType.TESTS:
                test_edge_ids.add(edge.source_symbol_id)
        elif edge.source_symbol_id == symbol.id and edge.target_symbol_id is not None:
            callee_ids.append(edge.target_symbol_id)
            if edge.type == RelationshipType.IMPORTS:
                import_ids.append(edge.target_symbol_id)

    symbols = SymbolRepo(db)
    related = symbols.by_ids([*caller_ids, *callee_ids], version_id=version_id, with_file=True)
    by_id = {row.id: row for row in related}

    callers = [by_id[key] for key in dict.fromkeys(caller_ids) if key in by_id]
    callees = [by_id[key] for key in dict.fromkeys(callee_ids) if key in by_id]
    imports = [by_id[key] for key in dict.fromkeys(import_ids) if key in by_id]
    tests = [
        row
        for row in callers
        if row.id in test_edge_ids
        or bool(row.is_test)
        or bool(getattr(getattr(row, "file", None), "is_test", False))
    ]

    endpoints = [row for row in callers if row.type == SymbolType.API_ENDPOINT]
    if symbol.type == SymbolType.API_ENDPOINT:
        endpoints.insert(0, symbol)

    metrics = getattr(symbol, "metrics", None)
    detail = SymbolDetail.model_validate(_symbol_read(symbol).model_dump())
    return detail.model_copy(
        update={
            "metrics": SymbolMetricsRead.model_validate(metrics) if metrics else None,
            "callers": [_symbol_read(row) for row in callers],
            "callees": [_symbol_read(row) for row in callees],
            "imports": [_symbol_read(row) for row in imports],
            "endpoints": [_endpoint_read(row) for row in endpoints],
            "tests": [_symbol_read(row) for row in tests],
            "source": _symbol_source(repository, symbol),
        }
    )


def _endpoint_read(symbol: Symbol) -> EndpointRead:
    """Project an ``api_endpoint`` symbol onto :class:`~app.schemas.symbol.EndpointRead`.

    The indexer stores endpoint symbols with ``qualified_name = "{METHOD} {route}"``,
    matching the analyzer's endpoint node labels, so the verb and the route are recovered
    by splitting on the first space.
    """
    method, _, route = str(symbol.qualified_name).partition(" ")
    return EndpointRead(
        method=(method or "ANY").upper(),
        path=route or str(symbol.qualified_name),
        handler_qualified_name=str(symbol.qualified_name),
        framework="",
        file_path=_file_path(symbol),
        line=int(symbol.start_line or 0),
        symbol_id=symbol.id,
    )


def _symbol_source(repository: Repository, symbol: Symbol) -> str | None:
    """Return the declaration's source text, or ``None`` when it cannot be read here.

    Slices ``[start_line, end_line]`` out of the file as it existed in the indexed
    revision. Degrades to ``None`` (never an error) when this host has no clone.
    """
    path = _file_path(symbol)
    version = getattr(symbol, "version", None)
    commit_sha = str(getattr(version, "commit_sha", "") or "")
    if not path or not commit_sha:
        return None
    text = read_repository_source(
        repository, commit_sha, path, max_bytes=settings.max_file_size_bytes
    )
    if text is None:
        return None
    start = max(int(symbol.start_line or 1), 1)
    end = max(int(symbol.end_line or start), start)
    lines = text.splitlines()
    return "\n".join(lines[start - 1 : end]) or None
