from __future__ import annotations

# Dependency-cycle detection.
#
# Cycles are one of the few *objective* architecture findings the product can make: an
# import cycle between modules, or a mutually recursive call chain across service
# boundaries, is a defect the risk engine weights and the review comments on
# (`FindingCategory.ARCHITECTURE`).
#
# Enumerating simple cycles is exponential in the worst case, so every entry point here
# is bounded three ways: by cycle length (`max_length`), by result count (`limit`) and by
# wall-clock time (`time_budget`). Detection therefore always terminates, and a report
# that hit a bound says so via `truncated` instead of silently under-reporting.
#
# `nodes_in_cycles` does *not* enumerate anything: membership of a cycle is exactly
# membership of a non-trivial strongly connected component, which is linear time.
import logging
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .model import HAS_NETWORKX, DependencyGraph, adjacency

if HAS_NETWORKX:  # pragma: no branch - trivial import guard
    import networkx as nx

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CYCLE_TYPES",
    "CycleReport",
    "cycle_report",
    "find_cycles",
    "find_import_cycles",
    "nodes_in_cycles",
    "strongly_connected_components",
]

#: Relationship types that make a cycle meaningful. `defines` and `exposes` are structural
#: containment edges and would report every class/member pair as a cycle candidate.
DEFAULT_CYCLE_TYPES: tuple[str, ...] = ("calls", "imports")

#: Maximum number of cycles returned by default.
_DEFAULT_LIMIT = 50

#: Maximum number of nodes in a reported cycle.
_DEFAULT_MAX_LENGTH = 12

#: Wall-clock budget (seconds) for one enumeration; exceeding it truncates the result.
_DEFAULT_TIME_BUDGET = 5.0


@dataclass(slots=True)
class CycleReport:
    """Summary of the dependency cycles found in a graph.

    Attributes:
        cycles: Call/import cycles as ordered node ids, shortest first. The first node is
            **not** repeated at the end.
        import_cycles: The subset that is a file-level import cycle — the actionable one.
        node_ids: Every node that participates in *any* cycle (from SCC membership, so it
            is complete even when enumeration was truncated).
        files: Sorted repository paths involved in a cycle.
        count: Number of enumerated cycles.
        longest: Length of the longest enumerated cycle.
        truncated: True when a bound stopped the enumeration early.
    """

    cycles: list[list[str]] = field(default_factory=list)
    import_cycles: list[list[str]] = field(default_factory=list)
    node_ids: set[str] = field(default_factory=set)
    files: list[str] = field(default_factory=list)
    count: int = 0
    longest: int = 0
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation of the report."""
        return {
            "cycles": [list(cycle) for cycle in self.cycles],
            "import_cycles": [list(cycle) for cycle in self.import_cycles],
            "node_ids": sorted(self.node_ids),
            "files": list(self.files),
            "count": self.count,
            "longest": self.longest,
            "truncated": self.truncated,
        }


# ---------------------------------------------------------------------------
# Strongly connected components
# ---------------------------------------------------------------------------


def _tarjan(adj: dict[str, list[str]]) -> list[list[str]]:
    """Iterative Tarjan SCC.

    Iterative rather than recursive because a 20 000-file repository easily exceeds
    CPython's recursion limit. Components and their members come back sorted, so the
    output is deterministic.
    """
    index: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    components: list[list[str]] = []
    counter = 0

    for root in adj:
        if root in index:
            continue
        work: list[tuple[str, int]] = [(root, 0)]
        while work:
            node, position = work[-1]
            if position == 0:
                index[node] = lowlink[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)
            descended = False
            neighbours = adj.get(node, ())
            for cursor in range(position, len(neighbours)):
                neighbour = neighbours[cursor]
                if neighbour not in index:
                    work[-1] = (node, cursor + 1)
                    work.append((neighbour, 0))
                    descended = True
                    break
                if neighbour in on_stack:
                    lowlink[node] = min(lowlink[node], index[neighbour])
            if descended:
                continue
            if lowlink[node] == index[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(sorted(component))
            work.pop()
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[node])

    components.sort(key=lambda item: (item[0] if item else "", len(item)))
    return components


def strongly_connected_components(
    graph: DependencyGraph,
    types: Iterable[str] | str | None = DEFAULT_CYCLE_TYPES,
    *,
    include_self_loops: bool = False,
) -> list[list[str]]:
    """Return the strongly connected components of the type-filtered graph.

    Every component is sorted, and the list is sorted by first member — deterministic
    output for snapshot tests and stable finding fingerprints.
    """
    adj = adjacency(graph, types, include_self_loops=include_self_loops)
    return _tarjan(adj)


def nodes_in_cycles(
    graph: DependencyGraph,
    types: Iterable[str] | str | None = DEFAULT_CYCLE_TYPES,
    *,
    include_self_loops: bool = False,
) -> set[str]:
    """Return every node that takes part in at least one cycle.

    Computed from SCC membership (linear time), so the answer is exact even for graphs
    far too large to enumerate cycles on.
    """
    adj = adjacency(graph, types, include_self_loops=include_self_loops)
    result: set[str] = set()
    for component in _tarjan(adj):
        if len(component) > 1:
            result.update(component)
        elif include_self_loops and component and component[0] in adj.get(component[0], ()):
            result.add(component[0])
    return result


# ---------------------------------------------------------------------------
# Cycle enumeration
# ---------------------------------------------------------------------------


def _canonical(cycle: Sequence[str]) -> tuple[str, ...]:
    """Rotate a cycle so it starts at its smallest node id, preserving direction."""
    if not cycle:
        return ()
    pivot = min(range(len(cycle)), key=lambda position: cycle[position])
    return tuple(cycle[pivot:]) + tuple(cycle[:pivot])


def _enumerate_with_networkx(
    adj: dict[str, list[str]],
    max_length: int,
    limit: int,
    deadline: float,
) -> tuple[list[tuple[str, ...]], bool]:
    """Enumerate cycles with ``networkx.simple_cycles``, consuming it under bounds."""
    digraph = nx.DiGraph()
    digraph.add_nodes_from(adj)
    for source, targets in adj.items():
        for target in targets:
            digraph.add_edge(source, target)

    try:
        generator = nx.simple_cycles(digraph, length_bound=max_length)
    except TypeError:  # pragma: no cover - networkx < 3.1
        generator = nx.simple_cycles(digraph)

    found: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    truncated = False
    inspected = 0
    inspection_cap = max(limit * 50, 1000)
    try:
        for cycle in generator:
            inspected += 1
            if len(cycle) <= max_length:
                canonical = _canonical(cycle)
                if canonical not in seen:
                    seen.add(canonical)
                    found.append(canonical)
            if len(found) >= limit or inspected >= inspection_cap:
                truncated = True
                break
            if time.monotonic() > deadline:
                truncated = True
                logger.debug("cycle enumeration hit its time budget after %d cycles", inspected)
                break
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("networkx cycle enumeration failed (%s); falling back", exc)
        return _enumerate_fallback(adj, max_length, limit, deadline)
    return found, truncated


def _enumerate_fallback(
    adj: dict[str, list[str]],
    max_length: int,
    limit: int,
    deadline: float,
) -> tuple[list[tuple[str, ...]], bool]:
    """Enumerate cycles without networkx.

    Each simple cycle is emitted exactly once by only exploring nodes that sort at or
    after the cycle's starting node. Recursion depth is bounded by ``max_length``.
    """
    order = {identifier: position for position, identifier in enumerate(sorted(adj))}
    found: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    state = {"truncated": False}

    def _dfs(start: str, node: str, path: list[str], on_path: set[str]) -> None:
        if len(found) >= limit:
            state["truncated"] = True
            return
        if time.monotonic() > deadline:
            state["truncated"] = True
            return
        for neighbour in adj.get(node, ()):
            if order[neighbour] < order[start]:
                continue
            if neighbour == start:
                canonical = _canonical(path)
                if canonical not in seen:
                    seen.add(canonical)
                    found.append(canonical)
                    if len(found) >= limit:
                        state["truncated"] = True
                        return
                continue
            if neighbour in on_path or len(path) >= max_length:
                continue
            path.append(neighbour)
            on_path.add(neighbour)
            _dfs(start, neighbour, path, on_path)
            path.pop()
            on_path.discard(neighbour)
            if state["truncated"]:
                return

    for start in sorted(adj):
        if state["truncated"]:
            break
        _dfs(start, start, [start], {start})
    return found, state["truncated"]


def _find_cycles_in_adjacency(
    adj: dict[str, list[str]],
    *,
    limit: int,
    max_length: int,
    time_budget: float,
) -> tuple[list[list[str]], bool]:
    """Enumerate bounded simple cycles inside one adjacency view."""
    bounded_limit = max(0, int(limit))
    bounded_length = max(2, int(max_length))
    if bounded_limit == 0 or not adj:
        return ([], False)

    # Only non-trivial strongly connected components can contain a cycle; restricting the
    # search to them is what keeps a 20 000-node graph tractable.
    components = [component for component in _tarjan(adj) if len(component) > 1]
    if not components:
        return ([], False)

    deadline = time.monotonic() + max(0.1, float(time_budget))
    collected: list[tuple[str, ...]] = []
    truncated = False
    for component in components:
        if len(collected) >= bounded_limit or time.monotonic() > deadline:
            truncated = True
            break
        members = set(component)
        restricted = {
            member: [target for target in adj.get(member, ()) if target in members]
            for member in component
        }
        remaining = bounded_limit - len(collected)
        if HAS_NETWORKX:
            found, hit_bound = _enumerate_with_networkx(
                restricted, bounded_length, remaining, deadline
            )
        else:
            found, hit_bound = _enumerate_fallback(
                restricted, bounded_length, remaining, deadline
            )
        collected.extend(found)
        truncated = truncated or hit_bound

    unique = sorted(set(collected), key=lambda cycle: (len(cycle), cycle))
    if len(unique) > bounded_limit:
        unique = unique[:bounded_limit]
        truncated = True
    return ([list(cycle) for cycle in unique], truncated)


def find_cycles(
    graph: DependencyGraph,
    *,
    limit: int = _DEFAULT_LIMIT,
    max_length: int = _DEFAULT_MAX_LENGTH,
    types: Iterable[str] | str | None = DEFAULT_CYCLE_TYPES,
    include_self_loops: bool = False,
    time_budget: float = _DEFAULT_TIME_BUDGET,
) -> list[list[str]]:
    """Find dependency cycles in the type-filtered graph.

    Args:
        graph: The dependency graph.
        limit: Maximum number of cycles returned.
        max_length: Maximum number of nodes per cycle; longer cycles are ignored because
            they are neither actionable nor cheap to enumerate.
        types: Relationship types to consider — ``("calls", "imports")`` by default.
        include_self_loops: When True, direct recursion (``A -> A``) counts as a cycle.
        time_budget: Wall-clock seconds the enumeration may spend.

    Returns:
        Cycles as ordered node id lists, shortest first, each rotated to start at its
        smallest node id and **without** repeating that node at the end. Deterministic.
    """
    adj = adjacency(graph, types, include_self_loops=include_self_loops)
    cycles, truncated = _find_cycles_in_adjacency(
        adj, limit=limit, max_length=max_length, time_budget=time_budget
    )
    if include_self_loops:
        loops = [[identifier] for identifier in sorted(adj) if identifier in adj.get(identifier, ())]
        cycles = (loops + cycles)[: max(0, int(limit))]
    if truncated:
        logger.debug("cycle search truncated at %d cycles", len(cycles))
    return cycles


def find_import_cycles(
    graph: DependencyGraph,
    *,
    limit: int = _DEFAULT_LIMIT,
    max_length: int = _DEFAULT_MAX_LENGTH,
    time_budget: float = _DEFAULT_TIME_BUDGET,
) -> list[list[str]]:
    """Find import cycles between **files** — the practically useful cycle query.

    Symbol-level nodes are excluded, so the result is a list of ``file::`` node ids that
    import each other, directly or transitively.
    """
    file_nodes = {node.id for node in graph.nodes() if node.kind == "file"}
    if not file_nodes:
        return []
    full = adjacency(graph, "imports", include_self_loops=False)
    adj = {
        identifier: [target for target in targets if target in file_nodes]
        for identifier, targets in full.items()
        if identifier in file_nodes
    }
    cycles, truncated = _find_cycles_in_adjacency(
        adj, limit=limit, max_length=max_length, time_budget=time_budget
    )
    if truncated:
        logger.debug("import cycle search truncated at %d cycles", len(cycles))
    return cycles


def cycle_report(
    graph: DependencyGraph,
    *,
    limit: int = _DEFAULT_LIMIT,
    max_length: int = _DEFAULT_MAX_LENGTH,
    types: Iterable[str] | str | None = DEFAULT_CYCLE_TYPES,
    time_budget: float = _DEFAULT_TIME_BUDGET,
) -> CycleReport:
    """Produce the full cycle summary consumed by the risk engine and the API.

    Combines the bounded enumeration (:func:`find_cycles`, :func:`find_import_cycles`)
    with the exact SCC-based membership set, so ``node_ids`` stays complete even when the
    enumerated ``cycles`` list was truncated.
    """
    adj = adjacency(graph, types, include_self_loops=False)
    cycles, truncated = _find_cycles_in_adjacency(
        adj, limit=limit, max_length=max_length, time_budget=time_budget
    )
    import_cycles = find_import_cycles(
        graph, limit=limit, max_length=max_length, time_budget=time_budget
    )
    members = nodes_in_cycles(graph, types)

    files: set[str] = set()
    for identifier in members:
        node = graph.get_node(identifier)
        if node is not None and node.file_path:
            files.add(node.file_path)

    return CycleReport(
        cycles=cycles,
        import_cycles=import_cycles,
        node_ids=members,
        files=sorted(files),
        count=len(cycles),
        longest=max((len(cycle) for cycle in cycles), default=0),
        truncated=truncated,
    )
