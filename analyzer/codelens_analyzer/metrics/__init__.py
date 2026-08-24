from __future__ import annotations

# Metrics engine of the CodeLens analyzer.
#
# Four layers, computed in this order during an indexing run:
#
#   loc         physical line counting (code / comment / blank), language aware
#   complexity  per-symbol cyclomatic, cognitive, nesting, Halstead and maintainability
#   coupling    Ca / Ce / instability / abstractness over the dependency graph
#   hotspots    complexity x churn x centrality x defects, ranked 0..100
#
# Typical use::
#
#     from codelens_analyzer.metrics import compute_symbol_metrics, count_loc
#
#     output = get_parser("python").parse_detailed(source, "app/services/draft.py")
#     counts = count_loc(source.decode(), "python")
#     metrics = compute_symbol_metrics(output)          # keyed by graph node id
#
#     # ... after the dependency graph exists ...
#     coupling = file_coupling(graph)
#     ranked = rank_hotspots(file_complexity, churn, coupling, defects)
#
# Importing this package is cheap and side-effect free: no tree-sitter grammar is loaded
# and networkx is never imported (the graph is read by duck typing), so the metrics layer
# still works in an environment where parsing is unavailable.
from .complexity import (
    COMPLEXITY_GRADE_BANDS,
    DECISION_NODE_TYPES,
    DEFINITION_NODE_TYPES,
    NESTED_FUNCTION_TYPES,
    NESTING_NODE_TYPES,
    cognitive_complexity,
    complexity_grade,
    compute_symbol_metrics,
    count_parameters,
    cyclomatic_complexity,
    halstead_volume,
    maintainability_index,
    max_nesting_depth,
)
from .coupling import (
    DEFAULT_EXCLUDED_EDGE_TYPES,
    CouplingMetrics,
    abstractness,
    coupling_metrics,
    file_coupling,
    god_objects,
    unstable_dependencies,
)
from .hotspots import (
    DEFAULT_HOTSPOT_WEIGHTS,
    HOTSPOT_COMPONENTS,
    HotspotScore,
    hotspot_matrix,
    hotspot_score,
    rank_hotspots,
)
from .loc import BLANK, CODE, COMMENT, classify_lines, comment_ratio, count_loc, loc_for_span

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "BLANK",
    "CODE",
    "COMMENT",
    "COMPLEXITY_GRADE_BANDS",
    "DECISION_NODE_TYPES",
    "DEFAULT_EXCLUDED_EDGE_TYPES",
    "DEFAULT_HOTSPOT_WEIGHTS",
    "DEFINITION_NODE_TYPES",
    "HOTSPOT_COMPONENTS",
    "NESTED_FUNCTION_TYPES",
    "NESTING_NODE_TYPES",
    "CouplingMetrics",
    "HotspotScore",
    "abstractness",
    "classify_lines",
    "cognitive_complexity",
    "comment_ratio",
    "complexity_grade",
    "compute_symbol_metrics",
    "count_loc",
    "count_parameters",
    "coupling_metrics",
    "cyclomatic_complexity",
    "file_coupling",
    "god_objects",
    "halstead_volume",
    "hotspot_matrix",
    "hotspot_score",
    "loc_for_span",
    "maintainability_index",
    "max_nesting_depth",
    "rank_hotspots",
    "unstable_dependencies",
]
