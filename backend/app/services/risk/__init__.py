"""The deterministic risk engine — CodeLens' source of truth for pull-request risk.

This package runs **before** the LLM and produces the score and the findings the product
actually stands behind (ADR-0008). It is pure arithmetic and graph lookups over
``app.services.analysis.signals.AnalysisSignals``, so every number it emits can be
reproduced from the persisted signals and defended to the author of the pull request.

Three modules, in dependency order:

``weights``
    The tuning surface: :data:`~app.services.risk.weights.DEFAULT_WEIGHTS` (the six
    component weights, validated to sum to 1.0 at import),
    :data:`~app.services.risk.weights.SATURATION` (the value of each raw signal that maps
    to 100), :data:`~app.services.risk.weights.DEFAULT_THRESHOLDS` (the risk bands), and
    :func:`~app.services.risk.weights.load_weights`, which resolves a repository's own
    profile with tenant isolation intact (ADR-0014).

``engine``
    :class:`~app.services.risk.engine.RiskEngine` — six log-saturated components, a
    weighted total, an optional ML blend capped at
    :data:`~app.services.risk.engine.ML_MAX_SHIFT` points, and hard floors for known-bad
    situations. Returns a :class:`~app.schemas.analysis.RiskBreakdown` whose
    ``explanations`` map carries one sentence per component naming the real numbers.

``rules``
    The findings that need no model: a breaking signature change with un-updated callers,
    a deleted exported symbol with live dependents, changed code with no test, a
    complexity spike, a dependency cycle, a hotspot file, and security tool output
    filtered to the diff. :func:`~app.services.risk.rules.run_all_rules` composes them so
    that one failing rule cannot cost the others.

Typical use from the analysis orchestrator::

    from app.services.risk import FindingScope, RiskEngine, load_weights, run_all_rules

    weights, thresholds = load_weights(db, repository)
    breakdown = RiskEngine().score(
        signals, weights, thresholds, ml_probability=predict_defect_probability(signals)
    )
    findings = run_all_rules(
        FindingScope(analysis.id, pull_request.id, repository.id),
        signals=signals,
        impact=impact,
        diff=diff,
        test_analysis=tests,
        changed_symbols=changed,
        cycles=cycles,
        hotspots=hotspots,
        tool_findings=tool_findings,
    )
"""

from __future__ import annotations

from app.services.risk.engine import (
    CHANGE_SIZE_WEIGHTS,
    CHURN_WEIGHTS,
    COMPLEXITY_WEIGHTS,
    CRITICAL_SECURITY_FLOOR,
    DEPENDENCY_IMPACT_WEIGHTS,
    ML_BLEND_WEIGHT,
    ML_MAX_SHIFT,
    NO_TESTS_FLOOR,
    SECURITY_WEIGHTS,
    TEST_COVERAGE_WEIGHTS,
    ComponentScore,
    RiskEngine,
    score_signals,
)
from app.services.risk.rules import (
    COMPLEXITY_DELTA_THRESHOLD,
    COMPLEXITY_THRESHOLD,
    HOTSPOT_PERCENTILE,
    ChangedSymbol,
    FindingScope,
    GraphEdgeView,
    GraphNodeView,
    ImpactIndex,
    breaking_change_findings,
    changed_lines,
    changed_paths,
    complexity_findings,
    cycle_findings,
    dedupe_key,
    deleted_symbol_findings,
    hotspot_findings,
    missing_test_findings,
    normalise_changed_symbols,
    run_all_rules,
    security_findings_from_tools,
)
from app.services.risk.weights import (
    COMPONENTS,
    DEFAULT_THRESHOLDS,
    DEFAULT_WEIGHTS,
    LINEAR_SIGNALS,
    SATURATION,
    level_for_score,
    load_weights,
    normalise_thresholds,
    normalise_weights,
    saturate,
)

__all__ = [
    "CHANGE_SIZE_WEIGHTS",
    "CHURN_WEIGHTS",
    "COMPLEXITY_DELTA_THRESHOLD",
    "COMPLEXITY_THRESHOLD",
    "COMPLEXITY_WEIGHTS",
    "COMPONENTS",
    "CRITICAL_SECURITY_FLOOR",
    "DEFAULT_THRESHOLDS",
    "DEFAULT_WEIGHTS",
    "DEPENDENCY_IMPACT_WEIGHTS",
    "HOTSPOT_PERCENTILE",
    "LINEAR_SIGNALS",
    "ML_BLEND_WEIGHT",
    "ML_MAX_SHIFT",
    "NO_TESTS_FLOOR",
    "SATURATION",
    "SECURITY_WEIGHTS",
    "TEST_COVERAGE_WEIGHTS",
    "ChangedSymbol",
    "ComponentScore",
    "FindingScope",
    "GraphEdgeView",
    "GraphNodeView",
    "ImpactIndex",
    "RiskEngine",
    "breaking_change_findings",
    "changed_lines",
    "changed_paths",
    "complexity_findings",
    "cycle_findings",
    "dedupe_key",
    "deleted_symbol_findings",
    "hotspot_findings",
    "level_for_score",
    "load_weights",
    "missing_test_findings",
    "normalise_changed_symbols",
    "normalise_thresholds",
    "normalise_weights",
    "run_all_rules",
    "saturate",
    "score_signals",
    "security_findings_from_tools",
]
