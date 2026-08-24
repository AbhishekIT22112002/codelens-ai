from __future__ import annotations

# Structural metrics over the dependency graph.
#
# These numbers feed three consumers:
#   * `symbol_metrics` / `file_metrics` rows (fan_in, fan_out, instability);
#   * the risk engine, which weights `max_fan_in`, hotspots and cycles;
#   * the architecture view, which ranks hub nodes and shows graph-level statistics.
#
# Fan-in and fan-out count **distinct neighbours**, not edges: a caller that calls the
# same function from five places still couples to it once, and counting edges would let a
# tight loop masquerade as architectural coupling.
#
# Direction, as always (see `graph/model.py`):
#     fan_in  = number of distinct nodes that DEPEND ON this node   (predecessors)
#     fan_out = number of distinct nodes this node DEPENDS ON       (successors)
#
# Expensive algorithms are guarded: betweenness centrality switches to a k-sample
# approximation above `APPROXIMATE_ABOVE_NODES`, refuses to run at all above
# `DEGREE_ONLY_ABOVE_NODES`, and any failure degrades to degree centrality rather than
# breaking an analysis run.
import logging
from collections import deque
from collections.abc import Iterable
from typing import Any

from .cycle_detection import (
    DEFAULT_CYCLE_TYPES,
    find_cycles,
    nodes_in_cycles,
    strongly_connected_components,
)
from .model import HAS_NETWORKX, DependencyGraph, adjacency, to_networkx_digraph

if HAS_NETWORKX:  # pragma: no branch - trivial import guard
    import networkx as nx

logger = logging.getLogger(__name__)

__all__ = [
    "APPROXIMATE_ABOVE_NODES",
    "CENTRALITY_KINDS",
    "DEGREE_ONLY_ABOVE_NODES",
    "annotate_metrics",
    "centrality",
    "coupling_between_files",
    "fan_in_out",
    "graph_stats",
    "hub_nodes",
    "instability",
    "pagerank",
]

#: Above this many nodes, betweenness centrality is approximated from a k-node sample.
APPROXIMATE_ABOVE_NODES = 2000

#: Above this many nodes, betweenness is not attempted at all — degree centrality is used.
DEGREE_ONLY_ABOVE_NODES = 20000

#: Sample size used for approximate betweenness on large graphs.
_DEFAULT_SAMPLE = 500

#: Fixed seed so the k-sample approximation is reproducible across runs.
_SAMPLE_SEED = 42

#: Centrality measures :func:`centrality` understands.
CENTRALITY_KINDS: frozenset[str] = frozenset(
    {"betweenness", "degree", "in_degree", "out_degree", "closeness", "pagerank"}
)

#: Power-iteration parameters for the networkx-free PageRank fallback.
_PAGERANK_ITERATIONS = 100
_PAGERANK_TOLERANCE = 1e-6


# ---------------------------------------------------------------------------
# Coupling
# ---------------------------------------------------------------------------


def fan_in_out(
    graph: DependencyGraph, types: Iterable[str] | str | None = None
) -> dict[str, tuple[int, int]]:
    """Return ``{node_id: (fan_in, fan_out)}`` for every node.

    ``fan_in`` counts the distinct nodes that depend on this one (its predecessors) and
    ``fan_out`` the distinct nodes it depends on (its successors). Self-references are
    ignored so recursion does not inflate coupling.

    Args:
        graph: The dependency graph.
        types: Optional relationship-type filter.
    """
    incoming: dict[str, set[str]] = {identifier: set() for identifier in graph.node_ids()}
    outgoing: dict[str, set[str]] = {identifier: set() for identifier in graph.node_ids()}
    for edge in graph.edges(types):
        if edge.source == edge.target:
            continue
        outgoing.setdefault(edge.source, set()).add(edge.target)
        incoming.setdefault(edge.target, set()).add(edge.source)
        incoming.setdefault(edge.source, set())
        outgoing.setdefault(edge.target, set())
    return {
        identifier: (len(incoming.get(identifier, ())), len(outgoing.get(identifier, ())))
        for identifier in graph.node_ids()
    }


def instability(fan_in: int, fan_out: int) -> float:
    """Return Martin's instability ``I = fan_out / (fan_in + fan_out)``.

    ``0.0`` means maximally stable (everyone depends on it, it depends on nobody) and
    ``1.0`` maximally unstable. An isolated node scores ``0.0``.
    """
    total = max(0, int(fan_in)) + max(0, int(fan_out))
    if total == 0:
        return 0.0
    return round(max(0, int(fan_out)) / total, 6)


def annotate_metrics(
    graph: DependencyGraph, types: Iterable[str] | str | None = None
) -> DependencyGraph:
    """Write ``fan_in`` / ``fan_out`` / ``instability`` into every node's ``attrs``.

    The API's ``GraphNodeRead`` reads these straight off the node payload, so the graph
    can be serialised without a second pass. Returns the same graph for chaining.
    """
    for identifier, (incoming, outgoing) in fan_in_out(graph, types).items():
        graph.update_node_attrs(
            identifier,
            fan_in=incoming,
            fan_out=outgoing,
            instability=instability(incoming, outgoing),
        )
    return graph


def coupling_between_files(
    graph: DependencyGraph, types: Iterable[str] | str | None = None
) -> dict[tuple[str, str], int]:
    """Return ``{(dependent_file, dependency_file): edge_count}``.

    Counts every cross-file relationship, whatever granularity it was found at: a call
    between two symbols contributes to the coupling of the files that declare them. Pairs
    involving external nodes (which have no file) are skipped.
    """
    counts: dict[tuple[str, str], int] = {}
    for edge in graph.edges(types):
        source = graph.get_node(edge.source)
        target = graph.get_node(edge.target)
        if source is None or target is None:
            continue
        if not source.file_path or not target.file_path:
            continue
        if source.file_path == target.file_path:
            continue
        key = (source.file_path, target.file_path)
        counts[key] = counts.get(key, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# Centrality
# ---------------------------------------------------------------------------


def _degree_centrality(graph: DependencyGraph) -> dict[str, float]:
    """Normalised total-degree centrality — the always-available fallback."""
    total = graph.node_count
    if total <= 1:
        return {identifier: 0.0 for identifier in graph.node_ids()}
    divisor = float(total - 1)
    return {
        identifier: round((incoming + outgoing) / divisor, 6)
        for identifier, (incoming, outgoing) in fan_in_out(graph).items()
    }


def _directional_centrality(graph: DependencyGraph, *, incoming_only: bool) -> dict[str, float]:
    """Normalised in- or out-degree centrality."""
    total = graph.node_count
    divisor = float(total - 1) if total > 1 else 1.0
    result: dict[str, float] = {}
    for identifier, (incoming, outgoing) in fan_in_out(graph).items():
        value = incoming if incoming_only else outgoing
        result[identifier] = round(value / divisor, 6) if total > 1 else 0.0
    return result


def centrality(
    graph: DependencyGraph,
    *,
    kind: str = "betweenness",
    k: int | None = None,
    types: Iterable[str] | str | None = None,
) -> dict[str, float]:
    """Return a centrality score in ``0.0..1.0`` for every node.

    Args:
        graph: The dependency graph.
        kind: One of :data:`CENTRALITY_KINDS`. ``"betweenness"`` (the default) highlights
            brokers — the symbols every change has to travel through.
        k: Sample size for approximate betweenness. ``None`` picks it automatically:
            exact below :data:`APPROXIMATE_ABOVE_NODES` nodes, a
            :data:`_DEFAULT_SAMPLE`-node sample above it.
        types: Optional relationship-type filter.

    Returns:
        ``{node_id: score}`` covering every node in the graph. Any failure — a missing
        networkx, an unsupported ``kind``, or an algorithm blowing up on a pathological
        graph — degrades to degree centrality and logs a warning instead of raising.
    """
    measure = (kind or "betweenness").strip().lower()
    if measure not in CENTRALITY_KINDS:
        logger.warning("unknown centrality kind %r; using degree centrality", kind)
        measure = "degree"

    if measure == "degree":
        return _degree_centrality(graph)
    if measure == "in_degree":
        return _directional_centrality(graph, incoming_only=True)
    if measure == "out_degree":
        return _directional_centrality(graph, incoming_only=False)
    if measure == "pagerank":
        return pagerank(graph, types=types)

    total = graph.node_count
    if total == 0:
        return {}
    if not HAS_NETWORKX:
        logger.debug("networkx unavailable; %s centrality falls back to degree", measure)
        return _degree_centrality(graph)
    if total > DEGREE_ONLY_ABOVE_NODES:
        logger.info(
            "graph has %d nodes (> %d); using degree centrality instead of %s",
            total,
            DEGREE_ONLY_ABOVE_NODES,
            measure,
        )
        return _degree_centrality(graph)

    digraph = to_networkx_digraph(graph, types)
    if digraph is None:  # pragma: no cover - guarded by HAS_NETWORKX above
        return _degree_centrality(graph)

    try:
        if measure == "closeness":
            scores = nx.closeness_centrality(digraph)
        else:
            sample = k
            if sample is None and total > APPROXIMATE_ABOVE_NODES:
                sample = _DEFAULT_SAMPLE
            if sample is not None:
                sample = max(1, min(int(sample), total))
                scores = nx.betweenness_centrality(digraph, k=sample, seed=_SAMPLE_SEED)
            else:
                scores = nx.betweenness_centrality(digraph)
    except Exception as exc:
        logger.warning("%s centrality failed (%s); using degree centrality", measure, exc)
        return _degree_centrality(graph)

    result = {identifier: 0.0 for identifier in graph.node_ids()}
    for identifier, score in scores.items():
        result[identifier] = round(float(score), 6)
    return result


def pagerank(
    graph: DependencyGraph,
    *,
    alpha: float = 0.85,
    types: Iterable[str] | str | None = None,
) -> dict[str, float]:
    """Return PageRank over the dependency graph.

    Because edges point from dependent to dependency, rank flows *towards* the things
    everything else relies on: the highest-ranked nodes are the load-bearing ones.

    Falls back to a plain power iteration when networkx is unavailable, and to a uniform
    distribution if even that fails to converge.
    """
    identifiers = graph.node_ids()
    if not identifiers:
        return {}

    if HAS_NETWORKX:
        digraph = to_networkx_digraph(graph, types)
        if digraph is not None:
            try:
                scores = nx.pagerank(digraph, alpha=alpha, weight="weight")
                return {
                    identifier: round(float(scores.get(identifier, 0.0)), 8)
                    for identifier in identifiers
                }
            except Exception as exc:
                logger.warning("networkx pagerank failed (%s); using power iteration", exc)

    return _pagerank_fallback(graph, alpha=alpha, types=types)


def _pagerank_fallback(
    graph: DependencyGraph,
    *,
    alpha: float,
    types: Iterable[str] | str | None,
) -> dict[str, float]:
    """Plain power-iteration PageRank with dangling-node redistribution."""
    adj = adjacency(graph, types)
    identifiers = list(adj)
    total = len(identifiers)
    if total == 0:
        return {}
    damping = min(0.99, max(0.0, float(alpha)))
    ranks = {identifier: 1.0 / total for identifier in identifiers}
    for _iteration in range(_PAGERANK_ITERATIONS):
        updated = {identifier: (1.0 - damping) / total for identifier in identifiers}
        dangling = 0.0
        for identifier in identifiers:
            targets = adj.get(identifier, ())
            share = ranks[identifier]
            if not targets:
                dangling += share
                continue
            contribution = damping * share / len(targets)
            for target in targets:
                updated[target] = updated.get(target, 0.0) + contribution
        if dangling:
            spread = damping * dangling / total
            for identifier in identifiers:
                updated[identifier] += spread
        delta = sum(abs(updated[identifier] - ranks[identifier]) for identifier in identifiers)
        ranks = updated
        if delta < _PAGERANK_TOLERANCE:
            break
    return {identifier: round(value, 8) for identifier, value in ranks.items()}


def hub_nodes(
    graph: DependencyGraph,
    top: int = 20,
    *,
    kind: str = "fan_in",
    types: Iterable[str] | str | None = None,
) -> list[tuple[str, float]]:
    """Return the most central nodes as ``(node_id, score)``, highest first.

    Args:
        graph: The dependency graph.
        top: How many nodes to return.
        kind: ``"fan_in"`` (default — most depended-upon), or any value accepted by
            :func:`centrality` (``"betweenness"``, ``"pagerank"``, ``"degree"`` ...).
        types: Optional relationship-type filter.

    Returns:
        At most ``top`` pairs sorted by descending score then ascending node id, so ties
        are broken deterministically.
    """
    count = max(0, int(top))
    if count == 0:
        return []
    if kind == "fan_in":
        scores: dict[str, float] = {
            identifier: float(incoming)
            for identifier, (incoming, _outgoing) in fan_in_out(graph, types).items()
        }
    else:
        scores = centrality(graph, kind=kind, types=types)
    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
    return [(identifier, score) for identifier, score in ranked[:count] if score > 0.0]


# ---------------------------------------------------------------------------
# Whole-graph statistics
# ---------------------------------------------------------------------------


def _weakly_connected_component_count(adj: dict[str, list[str]]) -> int:
    """Count weakly connected components with a breadth-first sweep."""
    undirected: dict[str, set[str]] = {identifier: set() for identifier in adj}
    for source, targets in adj.items():
        for target in targets:
            undirected.setdefault(source, set()).add(target)
            undirected.setdefault(target, set()).add(source)
    seen: set[str] = set()
    components = 0
    for start in adj:
        if start in seen:
            continue
        components += 1
        seen.add(start)
        queue = deque([start])
        while queue:
            current = queue.popleft()
            for neighbour in undirected.get(current, ()):
                if neighbour not in seen:
                    seen.add(neighbour)
                    queue.append(neighbour)
    return components


def _longest_chain(graph: DependencyGraph, adj: dict[str, list[str]]) -> int:
    """Return the longest dependency chain, measured in edges.

    Cycles are collapsed into their strongly connected component first, so the answer is
    well-defined even for a graph with import cycles. Runs in O(V + E).
    """
    components = strongly_connected_components(graph, None, include_self_loops=False)
    if not components:
        return 0
    component_of = {
        member: position for position, component in enumerate(components) for member in component
    }
    successors: dict[int, set[int]] = {position: set() for position in range(len(components))}
    indegree: dict[int, int] = {position: 0 for position in range(len(components))}
    for source, targets in adj.items():
        origin = component_of.get(source)
        if origin is None:
            continue
        for target in targets:
            destination = component_of.get(target)
            if destination is None or destination == origin:
                continue
            if destination not in successors[origin]:
                successors[origin].add(destination)
                indegree[destination] += 1

    depth = dict.fromkeys(successors, 0)
    queue = deque(sorted(position for position, count in indegree.items() if count == 0))
    while queue:
        current = queue.popleft()
        for following in sorted(successors[current]):
            depth[following] = max(depth[following], depth[current] + 1)
            indegree[following] -= 1
            if indegree[following] == 0:
                queue.append(following)
    return max(depth.values(), default=0)


def graph_stats(graph: DependencyGraph) -> dict[str, Any]:
    """Return a summary of the whole graph for dashboards and health checks.

    Returns:
        A JSON-serialisable dict with:

        ``nodes``, ``edges``, ``nodes_by_kind``, ``edges_by_type``, ``symbols``,
        ``files``, ``external``, ``endpoints``, ``tests``, ``resolved_edges``,
        ``unresolved_edges``, ``resolution_rate``, ``density``, ``avg_degree``,
        ``max_fan_in``, ``max_fan_out``, ``self_loops``, ``components``,
        ``max_depth`` (longest dependency chain, cycle-safe) and ``cycles`` /
        ``nodes_in_cycles`` (bounded — see :mod:`~codelens_analyzer.graph.cycle_detection`).
    """
    nodes = graph.nodes()
    edges = graph.edges()
    node_total = len(nodes)
    edge_total = len(edges)

    nodes_by_kind: dict[str, int] = {}
    endpoints = 0
    tests = 0
    for node in nodes:
        nodes_by_kind[node.kind] = nodes_by_kind.get(node.kind, 0) + 1
        if node.symbol_type == "api_endpoint":
            endpoints += 1
        if node.is_test:
            tests += 1

    edges_by_type: dict[str, int] = {}
    resolved = 0
    self_loops = 0
    for edge in edges:
        edges_by_type[edge.type] = edges_by_type.get(edge.type, 0) + 1
        if edge.resolved:
            resolved += 1
        if edge.source == edge.target:
            self_loops += 1

    coupling = fan_in_out(graph)
    max_fan_in = max((value[0] for value in coupling.values()), default=0)
    max_fan_out = max((value[1] for value in coupling.values()), default=0)

    adj = adjacency(graph, None, include_self_loops=False)
    density = edge_total / (node_total * (node_total - 1)) if node_total > 1 else 0.0
    avg_degree = (2 * edge_total / node_total) if node_total else 0.0

    cycles = find_cycles(graph, limit=50, types=DEFAULT_CYCLE_TYPES)

    return {
        "nodes": node_total,
        "edges": edge_total,
        "nodes_by_kind": nodes_by_kind,
        "edges_by_type": edges_by_type,
        "symbols": nodes_by_kind.get("symbol", 0),
        "files": nodes_by_kind.get("file", 0),
        "external": nodes_by_kind.get("external", 0),
        "endpoints": endpoints,
        "tests": tests,
        "resolved_edges": resolved,
        "unresolved_edges": edge_total - resolved,
        "resolution_rate": round(resolved / edge_total, 4) if edge_total else 0.0,
        "density": round(density, 6),
        "avg_degree": round(avg_degree, 3),
        "max_fan_in": max_fan_in,
        "max_fan_out": max_fan_out,
        "self_loops": self_loops,
        "components": _weakly_connected_component_count(adj),
        "max_depth": _longest_chain(graph, adj),
        "cycles": len(cycles),
        "nodes_in_cycles": len(nodes_in_cycles(graph)),
    }
