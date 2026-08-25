"""The analysis pipeline — everything between a webhook and a published review.

This package is the spine of CodeLens. Its modules form a straight line, each one consuming
the previous one's output, and the orchestrator is the only place that line is written down:

``ingestion``
    Gets an analysable working tree onto disk. Clones or fetches, guarantees both the base
    and the head commit are present, enforces the size ceilings, and scrubs the installation
    token out of every path an error can take.
``indexer``
    Turns a parsed checkout into rows — files, symbols, relationships, metrics — in one
    transaction with client-side ids (ADR-0015), then hands the same parse results to the
    vector index.
``diff_analysis``
    Turns a unified diff into *declarations*: what was added, removed, re-signed or rewritten,
    against the merge base and re-parsing only what changed (ADR-0016).
``impact``
    Answers "what else breaks?" with the recursive-CTE traversal, and renders the sub-graph
    the UI draws.
``test_analysis``
    Infers which tests relate to the changed code. Inferred linkage, never measured coverage
    (ADR-0013).
``static_analysis``
    Runs the external tools over the diff and keeps only what the diff touched.
``signals``
    Flattens all of the above into one JSON-serialisable dataclass — the *only* input to the
    risk engine, and the only thing persisted in ``pr_analyses.signals``.
``orchestrator``
    The state machine: stage transitions, essential-versus-degradable failure handling, and
    the retry/dead-letter classification the Celery layer depends on.

Everything is exported from here so that a worker, an endpoint or a test has one import
site::

    from app.services.analysis import run_pull_request_analysis, run_repository_index
"""

from __future__ import annotations

from app.services.analysis.diff_analysis import (
    BREAKING_CHANGE_KINDS,
    MAX_DIFF_FILES,
    DiffAnalysis,
    analyse_diff,
    changed_symbol_map,
    compute_raw_diff,
)
from app.services.analysis.impact import (
    API_WEIGHT,
    DEFAULT_MAX_DEPTH,
    IMPACT_EDGE_TYPES,
    MAX_CYCLES,
    TEST_WEIGHT,
    ImpactedSymbol,
    ImpactResult,
    blast_radius,
    compute_impact,
    compute_impact_for_symbol,
)
from app.services.analysis.indexer import (
    CHURN_WINDOWS,
    PERSIST_STAGES,
    SYNTHETIC_SYMBOL_TYPES,
    IndexStats,
    index_version,
    is_synthetic_declaration,
    module_qualified_name,
)
from app.services.analysis.ingestion import (
    DEFAULT_CLONE_DEPTH,
    PR_CLONE_DEPTH,
    CloneHandle,
    cleanup_stale_clones,
    clone_or_fetch,
    discover_files,
    disk_free_bytes,
    repo_limits,
)
from app.services.analysis.orchestrator import (
    ESSENTIAL_STAGES,
    INDEX_PROGRESS,
    PR_PROGRESS,
    StageErrors,
    classify_exception,
    run_pull_request_analysis,
    run_repository_index,
)
from app.services.analysis.signals import (
    SECURITY_CATEGORIES,
    AnalysisSignals,
    ChangedSymbolMetric,
    SignatureChange,
    build_signals,
)
from app.services.analysis.static_analysis import (
    DIFF_CONTEXT,
    MAX_TITLE_LENGTH,
    TOOL_CONFIDENCE,
    StaticAnalysisResult,
    run_static_analysis,
    to_finding_create,
)
from app.services.analysis.test_analysis import (
    MAX_HEURISTIC_LOOKUPS,
    MAX_SUGGESTIONS,
    UNTESTABLE_SYMBOL_TYPES,
    RelatedTest,
    TestAnalysis,
    UncoveredSymbol,
    analyse_tests,
    suggest_test_names,
)

__all__ = [
    "API_WEIGHT",
    "BREAKING_CHANGE_KINDS",
    "CHURN_WINDOWS",
    "DEFAULT_CLONE_DEPTH",
    "DEFAULT_MAX_DEPTH",
    "DIFF_CONTEXT",
    "ESSENTIAL_STAGES",
    "IMPACT_EDGE_TYPES",
    "INDEX_PROGRESS",
    "MAX_CYCLES",
    "MAX_DIFF_FILES",
    "MAX_HEURISTIC_LOOKUPS",
    "MAX_SUGGESTIONS",
    "MAX_TITLE_LENGTH",
    "PERSIST_STAGES",
    "PR_CLONE_DEPTH",
    "PR_PROGRESS",
    "SECURITY_CATEGORIES",
    "SYNTHETIC_SYMBOL_TYPES",
    "TEST_WEIGHT",
    "TOOL_CONFIDENCE",
    "UNTESTABLE_SYMBOL_TYPES",
    "AnalysisSignals",
    "ChangedSymbolMetric",
    "CloneHandle",
    "DiffAnalysis",
    "ImpactResult",
    "ImpactedSymbol",
    "IndexStats",
    "RelatedTest",
    "SignatureChange",
    "StageErrors",
    "StaticAnalysisResult",
    "TestAnalysis",
    "UncoveredSymbol",
    "analyse_diff",
    "analyse_tests",
    "blast_radius",
    "build_signals",
    "changed_symbol_map",
    "classify_exception",
    "cleanup_stale_clones",
    "clone_or_fetch",
    "compute_impact",
    "compute_impact_for_symbol",
    "compute_raw_diff",
    "discover_files",
    "disk_free_bytes",
    "index_version",
    "is_synthetic_declaration",
    "module_qualified_name",
    "repo_limits",
    "run_pull_request_analysis",
    "run_repository_index",
    "run_static_analysis",
    "suggest_test_names",
    "to_finding_create",
]
