from __future__ import annotations

# Graph traversal — the queries that answer "what breaks if I change this?".
#
# Direction matters and is fixed by the convention in `graph/model.py`: an edge points
# from the dependent to the dependency, so
#
#     bfs_dependents(...)    walks edges BACKWARDS (predecessors) -> impact / blast radius
#     bfs_dependencies(...)  walks edges FORWARDS  (successors)   -> what a symbol needs
#
# Every traversal here is:
#   * multi-root      — a pull request changes several symbols at once;
#   * bounded         — `max_depth` and `limit` are always enforced, and `truncated`
#                       tells the caller the answer is partial;
#   * deterministic   — results are ordered by (depth, node id), never by hash order,
#                       so two runs of the same analysis produce identical output and
#                       identical `dedupe_key`s downstream.
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .model import DependencyGraph, GraphNode

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_MAX_DEPTH",
    "TraversalHit",
    "TraversalResult",
    "all_simple_paths",
    "bfs_dependencies",
    "bfs_dependents",
    "impacted_subgraph",
    "reachable_files",
    "shortest_path",
    "transitive_closure_size",
]

#: Default traversal depth, matching `ImpactAnalysisRequest.max_depth`.
DEFAULT_MAX_DEPTH = 5

#: Default cap on the number of hits a single traversal may return.
DEFAULT_LIMIT = 2000

#: Depth used when a caller asks for an "unbounded" traversal.
_UNBOUNDED_DEPTH = 64

#: Direction aliases accepted by the direction-taking helpers.
_DEPENDENT_ALIASES = frozenset({"dependents", "dependent", "in", "reverse", "up", "impact"})
_DEPENDENCY_ALIASES = frozenset({"dependencies", "dependency", "out", "forward", "down"})


@dataclass(slots=True)
class TraversalHit:
    """One node discovered by a bounded traversal.

    Attributes:
        node_id: Id of the discovered node.
        node: The :class:`GraphNode`, or ``None`` when the id has no node (never happens
            for graphs produced by the builder, which materialises every endpoint).
        depth: Number of edges between the nearest root and this node (roots are 0, so
            every hit has ``depth >= 1``).
        path: Node ids from the root to this node, inclusive — ``len(path) == depth + 1``.
        edge_types: Relationship type of each hop along ``path`` — ``len == depth``.
    """

    node_id: str
    node: GraphNode | None = None
    depth: int = 0
    path: list[str] = field(default_factory=list)
    edge_types: list[str] = field(default_factory=list)

    @property
    def root(self) -> str:
        """The root this node was reached from."""
        return self.path[0] if self.path else self.node_id

    @property
    def file_path(self) -> str:
        """File the hit lives in (``""`` for external nodes)."""
        return self.node.file_path if self.node is not None else ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation of this hit."""
        return {
            "node_id": self.node_id,
            "depth": self.depth,
            "path": list(self.path),
            "edge_types": list(self.edge_types),
            "node": self.node.to_dict() if self.node is not None else None,
        }


@dataclass(slots=True)
class TraversalResult:
    """The outcome of a bounded traversal.

    Attributes:
        hits: Discovered nodes ordered by ``(depth, node_id)``; roots are never included.
        truncated: True when ``limit`` stopped the traversal before it was exhausted, so
            the caller must present the answer as a lower bound.
        max_depth_reached: Depth of the deepest hit (0 when nothing was found).
    """

    hits: list[TraversalHit] = field(default_factory=list)
    truncated: bool = False
    max_depth_reached: int = 0

    @property
    def node_ids(self) -> list[str]:
        """Ids of every hit, in result order."""
        return [hit.node_id for hit in self.hits]

    @property
    def direct(self) -> list[TraversalHit]:
        """Hits at depth 1 — the *direct* dependents/dependencies."""
        return [hit for hit in self.hits if hit.depth == 1]

    @property
    def indirect(self) -> list[TraversalHit]:
        """Hits at depth 2 or deeper."""
        return [hit for hit in self.hits if hit.depth > 1]

    def by_depth(self) -> dict[int, list[str]]:
        """Group hit ids by depth."""
        grouped: dict[int, list[str]] = {}
        for hit in self.hits:
            grouped.setdefault(hit.depth, []).append(hit.node_id)
        return grouped

    def files(self) -> set[str]:
        """Distinct file paths touched by the hits."""
        return {hit.file_path for hit in self.hits if hit.file_path}

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation of the whole result."""
        return {
            "hits": [hit.to_dict() for hit in self.hits],
            "truncated": self.truncated,
            "max_depth_reached": self.max_depth_reached,
            "count": len(self.hits),
        }

    def __iter__(self) -> Any:
        return iter(self.hits)

    def __len__(self) -> int:
        return len(self.hits)


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _clean_roots(graph: DependencyGraph, roots: Iterable[str] | str) -> list[str]:
    """Return the sorted, de-duplicated roots that actually exist in ``graph``."""
    if isinstance(roots, str):
        candidates: list[str] = [roots]
    elif roots is None:
        candidates = []
    else:
        # Materialise first: `roots` may be a generator, and it is scanned twice below.
        candidates = [identifier for identifier in roots if isinstance(identifier, str)]
    known = {identifier for identifier in candidates if identifier and identifier in graph}
    missing = [
        identifier
        for identifier in candidates
        if identifier and identifier not in known
    ]
    if missing:
        logger.debug("ignoring %d unknown traversal root(s): %s", len(missing), missing[:5])
    return sorted(known)


def _is_dependent_direction(direction: str) -> bool:
    """True for the reverse ('who depends on me') direction."""
    normalized = (direction or "").strip().lower()
    if normalized in _DEPENDENT_ALIASES:
        return True
    if normalized in _DEPENDENCY_ALIASES:
        return False
    logger.debug("unknown traversal direction %r; defaulting to dependents", direction)
    return True


def _traverse(
    graph: DependencyGraph,
    roots: Iterable[str] | str,
    *,
    forward: bool,
    max_depth: int,
    types: Iterable[str] | str | None,
    limit: int,
) -> TraversalResult:
    """Breadth-first traversal shared by the public entry points.

    Explores level by level, expanding nodes in sorted id order, so both the hit order
    and the recorded path are stable across runs.
    """
    result = TraversalResult()
    start = _clean_roots(graph, roots)
    if not start:
        return result
    depth_cap = max(0, int(max_depth))
    hit_cap = max(0, int(limit))
    if depth_cap == 0 or hit_cap == 0:
        return result

    visited: set[str] = set(start)
    frontier: list[tuple[str, list[str], list[str]]] = [
        (identifier, [identifier], []) for identifier in start
    ]
    depth = 0
    while frontier and depth < depth_cap:
        depth += 1
        discovered: dict[str, tuple[list[str], list[str]]] = {}
        for identifier, path, edge_types in frontier:
            edges = (
                graph.out_edges(identifier, types)
                if forward
                else graph.in_edges(identifier, types)
            )
            for edge in sorted(
                edges, key=lambda item: (item.target if forward else item.source, item.type)
            ):
                neighbour = edge.target if forward else edge.source
                if neighbour in visited or neighbour in discovered:
                    continue
                discovered[neighbour] = ([*path, neighbour], [*edge_types, edge.type])

        next_frontier: list[tuple[str, list[str], list[str]]] = []
        for neighbour in sorted(discovered):
            if len(result.hits) >= hit_cap:
                result.truncated = True
                break
            path, edge_types = discovered[neighbour]
            visited.add(neighbour)
            result.hits.append(
                TraversalHit(
                    node_id=neighbour,
                    node=graph.get_node(neighbour),
                    depth=depth,
                    path=path,
                    edge_types=edge_types,
                )
            )
            result.max_depth_reached = depth
            next_frontier.append((neighbour, path, edge_types))
        if result.truncated:
            break
        frontier = next_frontier

    return result


# ---------------------------------------------------------------------------
# Public traversals
# ---------------------------------------------------------------------------


def bfs_dependents(
    graph: DependencyGraph,
    roots: Iterable[str] | str,
    max_depth: int = DEFAULT_MAX_DEPTH,
    types: Iterable[str] | str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> TraversalResult:
    """Find everything that would be affected by changing ``roots``.

    Walks edges **backwards** (predecessors), because an edge points from the dependent
    to its dependency. This is the blast-radius query behind ``symbols_affected``,
    ``apis_affected`` and ``tests_affected``.

    Args:
        graph: The dependency graph.
        roots: One node id or an iterable of them; unknown ids are ignored.
        max_depth: Maximum number of hops (0 disables the traversal).
        types: Optional relationship-type filter, e.g. ``("calls", "imports")``.
        limit: Maximum number of hits; reaching it sets ``truncated``.

    Returns:
        A :class:`TraversalResult` whose hits never include the roots themselves.
    """
    return _traverse(
        graph, roots, forward=False, max_depth=max_depth, types=types, limit=limit
    )


def bfs_dependencies(
    graph: DependencyGraph,
    roots: Iterable[str] | str,
    max_depth: int = DEFAULT_MAX_DEPTH,
    types: Iterable[str] | str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> TraversalResult:
    """Find everything ``roots`` rely on, walking edges **forwards** (successors).

    Arguments and return value mirror :func:`bfs_dependents`.
    """
    return _traverse(graph, roots, forward=True, max_depth=max_depth, types=types, limit=limit)


def shortest_path(
    graph: DependencyGraph,
    src: str,
    dst: str,
    *,
    types: Iterable[str] | str | None = None,
) -> list[str] | None:
    """Return the shortest dependency path ``src -> ... -> dst``, or ``None``.

    Follows edges in their natural direction ("``src`` depends on ``dst`` via ..."), so
    to explain *why* a change to ``dst`` reaches ``src`` call it as
    ``shortest_path(graph, dependent, changed_symbol)``.
    """
    if src not in graph or dst not in graph:
        return None
    if src == dst:
        return [src]
    previous: dict[str, str] = {src: src}
    frontier = [src]
    while frontier:
        next_frontier: list[str] = []
        for identifier in frontier:
            for neighbour in graph.successors(identifier, types):
                if neighbour in previous:
                    continue
                previous[neighbour] = identifier
                if neighbour == dst:
                    return _rebuild_path(previous, src, dst)
                next_frontier.append(neighbour)
        frontier = sorted(next_frontier)
    return None


def _rebuild_path(previous: dict[str, str], src: str, dst: str) -> list[str]:
    """Walk the predecessor map backwards to materialise a path."""
    path = [dst]
    current = dst
    while current != src:
        current = previous[current]
        path.append(current)
    path.reverse()
    return path


def all_simple_paths(
    graph: DependencyGraph,
    src: str,
    dst: str,
    cutoff: int = 6,
    *,
    types: Iterable[str] | str | None = None,
    limit: int = 100,
) -> list[list[str]]:
    """Enumerate simple dependency paths from ``src`` to ``dst``.

    Args:
        graph: The dependency graph.
        src: Start node id.
        dst: End node id.
        cutoff: Maximum number of edges in a path; keeps the search bounded.
        types: Optional relationship-type filter.
        limit: Maximum number of paths returned.

    Returns:
        Paths sorted by length and then lexicographically, so output is deterministic.
        An empty list when either endpoint is unknown or nothing connects them.
    """
    if src not in graph or dst not in graph:
        return []
    max_edges = max(0, int(cutoff))
    max_paths = max(0, int(limit))
    if max_paths == 0:
        return []
    if src == dst:
        return [[src]]

    found: list[list[str]] = []
    path: list[str] = [src]
    on_path: set[str] = {src}
    # (node, iterator over its successors) — an explicit stack keeps deep graphs safe.
    stack: list[tuple[str, list[str], int]] = [(src, graph.successors(src, types), 0)]
    while stack and len(found) < max_paths:
        node, neighbours, position = stack[-1]
        if position >= len(neighbours) or len(path) > max_edges:
            stack.pop()
            on_path.discard(path.pop())
            continue
        stack[-1] = (node, neighbours, position + 1)
        neighbour = neighbours[position]
        if neighbour == dst:
            found.append([*path, dst])
            continue
        if neighbour in on_path or len(path) >= max_edges:
            continue
        path.append(neighbour)
        on_path.add(neighbour)
        stack.append((neighbour, graph.successors(neighbour, types), 0))

    found.sort(key=lambda item: (len(item), item))
    return found[:max_paths]


def impacted_subgraph(
    graph: DependencyGraph,
    roots: Iterable[str] | str,
    max_depth: int = DEFAULT_MAX_DEPTH,
    *,
    types: Iterable[str] | str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> DependencyGraph:
    """Return the sub-graph of ``roots`` plus everything they impact.

    The result is a detached copy whose nodes are annotated for the frontend renderer:
    ``attrs["depth"]`` (0 for roots), ``attrs["is_impacted"]`` and ``attrs["is_root"]``.
    ``attrs["truncated"]`` is set on every root when the traversal hit ``limit``.
    """
    start = _clean_roots(graph, roots)
    result = _traverse(graph, start, forward=False, max_depth=max_depth, types=types, limit=limit)
    selected = set(start) | {hit.node_id for hit in result.hits}
    sub = graph.subgraph(selected)
    for identifier in start:
        sub.update_node_attrs(identifier, depth=0, is_root=True, is_impacted=False)
        if result.truncated:
            sub.update_node_attrs(identifier, truncated=True)
    for hit in result.hits:
        sub.update_node_attrs(hit.node_id, depth=hit.depth, is_impacted=True, is_root=False)
    return sub


def reachable_files(
    graph: DependencyGraph,
    roots: Iterable[str] | str,
    direction: str = "dependents",
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    types: Iterable[str] | str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> set[str]:
    """Return the repository files reachable from ``roots``.

    Args:
        graph: The dependency graph.
        roots: Start node ids.
        direction: ``"dependents"`` (reverse — files that would need re-testing) or
            ``"dependencies"`` (forward — files the roots rely on).
        max_depth: Traversal depth.
        types: Optional relationship-type filter.
        limit: Traversal hit cap.

    Returns:
        Distinct repository-relative paths, excluding external nodes. The roots' own
        files are included.
    """
    forward = not _is_dependent_direction(direction)
    start = _clean_roots(graph, roots)
    result = _traverse(graph, start, forward=forward, max_depth=max_depth, types=types, limit=limit)
    paths: set[str] = set()
    for identifier in start:
        node = graph.get_node(identifier)
        if node is not None and node.file_path:
            paths.add(node.file_path)
    for hit in result.hits:
        if hit.file_path:
            paths.add(hit.file_path)
    return paths


def transitive_closure_size(
    graph: DependencyGraph,
    root: str,
    direction: str = "dependents",
    max_depth: int | None = None,
    *,
    types: Iterable[str] | str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> int:
    """Count the distinct nodes reachable from ``root``, excluding ``root`` itself.

    Args:
        graph: The dependency graph.
        root: The node to measure.
        direction: ``"dependents"`` (reverse) or ``"dependencies"`` (forward).
        max_depth: Depth bound; ``None`` means "practically unbounded" (64 hops).
        types: Optional relationship-type filter.
        limit: Hit cap — the count saturates here, which is exactly the behaviour the
            risk engine wants for a blast radius.

    Returns:
        The number of reachable nodes (never negative).
    """
    forward = not _is_dependent_direction(direction)
    depth = _UNBOUNDED_DEPTH if max_depth is None else max_depth
    result = _traverse(graph, root, forward=forward, max_depth=depth, types=types, limit=limit)
    return len(result.hits)
