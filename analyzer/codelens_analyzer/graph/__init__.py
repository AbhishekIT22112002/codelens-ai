from __future__ import annotations

# The CodeLens dependency-graph engine.
#
# Typical use from the indexer:
#
#     from codelens_analyzer.graph import build_graph, annotate_metrics, cycle_report
#
#     graph = build_graph(parsed_files, resolutions)
#     annotate_metrics(graph)
#     report = cycle_report(graph)
#
# ...and from the API, rebuilding a stored graph without re-parsing anything:
#
#     from codelens_analyzer.graph import build_graph_from_records, bfs_dependents
#
#     graph = build_graph_from_records(symbol_rows, relationship_rows)
#     impact = bfs_dependents(graph, changed_node_ids, max_depth=5)
#
# EDGE DIRECTION: every edge points from the dependent to the dependency
# (caller -> callee, importer -> imported, subclass -> superclass). "Who is affected if I
# change X" is therefore a *reverse* traversal — `bfs_dependents` / `predecessors` — and
# "what does X rely on" is a forward one. See `graph/model.py` for the full contract.
import logging

from .builder import (
    add_test_edges,
    build_graph,
    build_graph_from_records,
    call_key,
    import_key,
    inheritance_key,
)
from .cycle_detection import (
    DEFAULT_CYCLE_TYPES,
    CycleReport,
    cycle_report,
    find_cycles,
    find_import_cycles,
    nodes_in_cycles,
    strongly_connected_components,
)
from .metrics import (
    CENTRALITY_KINDS,
    annotate_metrics,
    centrality,
    coupling_between_files,
    fan_in_out,
    graph_stats,
    hub_nodes,
    instability,
    pagerank,
)
from .model import (
    EDGE_TYPES,
    EXTERNAL_NODE_PREFIX,
    HAS_NETWORKX,
    KIND_EXTERNAL,
    KIND_FILE,
    KIND_SYMBOL,
    NODE_KINDS,
    DependencyGraph,
    GraphEdge,
    GraphNode,
    adjacency,
    external_node_id,
    make_edge_id,
    to_networkx_digraph,
)
from .traversal import (
    DEFAULT_LIMIT,
    DEFAULT_MAX_DEPTH,
    TraversalHit,
    TraversalResult,
    all_simple_paths,
    bfs_dependencies,
    bfs_dependents,
    impacted_subgraph,
    reachable_files,
    shortest_path,
    transitive_closure_size,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CENTRALITY_KINDS",
    "DEFAULT_CYCLE_TYPES",
    "DEFAULT_LIMIT",
    "DEFAULT_MAX_DEPTH",
    "EDGE_TYPES",
    "EXTERNAL_NODE_PREFIX",
    "HAS_NETWORKX",
    "KIND_EXTERNAL",
    "KIND_FILE",
    "KIND_SYMBOL",
    "NODE_KINDS",
    "CycleReport",
    "DependencyGraph",
    "GraphEdge",
    "GraphNode",
    "TraversalHit",
    "TraversalResult",
    "add_test_edges",
    "adjacency",
    "all_simple_paths",
    "annotate_metrics",
    "bfs_dependencies",
    "bfs_dependents",
    "build_graph",
    "build_graph_from_records",
    "call_key",
    "centrality",
    "coupling_between_files",
    "cycle_report",
    "external_node_id",
    "fan_in_out",
    "find_cycles",
    "find_import_cycles",
    "graph_stats",
    "hub_nodes",
    "impacted_subgraph",
    "import_key",
    "inheritance_key",
    "instability",
    "make_edge_id",
    "nodes_in_cycles",
    "pagerank",
    "reachable_files",
    "shortest_path",
    "strongly_connected_components",
    "to_networkx_digraph",
    "transitive_closure_size",
]
