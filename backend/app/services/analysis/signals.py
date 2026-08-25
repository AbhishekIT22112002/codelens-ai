"""The deterministic evidence bundle handed to the risk engine.

This module is the **narrow waist** of the whole analysis pipeline. Everything upstream of
it -- the diff, the graph traversal, the test linkage, the static-analysis tools, git
history -- produces rich, awkward, expensive objects. Everything downstream of it -- the
risk engine, the rule findings, the ML blend, the persisted ``pr_analyses.signals`` blob --
consumes exactly one flat, JSON-serialisable dataclass.

Two consequences follow, and both are deliberate:

* :func:`build_signals` is a **pure function of its arguments**. It opens no session, reads
  no file and calls no service. That is what makes the risk score reproducible: given the
  same :class:`AnalysisSignals`, the engine returns the same number today and in six
  months, whether the signals were just computed or loaded back out of JSONB.
* Every field carries a source comment naming *where the number comes from*. When a pull
  request author asks "why is this HIGH?", the chain from their diff to the score has to be
  followable by a human, not just by a debugger.

``AnalysisSignals`` mirrors :class:`app.schemas.analysis.SignalsRead` field for field (plus
a few documented extras the ML feature builder can use), so
``SignalsRead.model_validate(signals)`` and ``AnalysisSignals(**stored)`` both work.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from app.services.analysis.diff_analysis import DiffAnalysis
    from app.services.analysis.impact import ImpactResult
    from app.services.analysis.static_analysis import StaticAnalysisResult
    from app.services.analysis.test_analysis import TestAnalysis

__all__ = [
    "SECURITY_CATEGORIES",
    "AnalysisSignals",
    "ChangedSymbolMetric",
    "SignatureChange",
    "build_signals",
]

logger = get_logger(__name__)

#: Finding categories that count towards the risk engine's ``security`` component.
#: Mirrors ``app.services.risk.rules._SECURITY_CATEGORIES`` -- the two must agree, or a
#: finding would be published as a security problem without moving the security score.
SECURITY_CATEGORIES: frozenset[str] = frozenset({"security", "vulnerable_dependency"})

#: Categories that specifically mean "a dependency you ship has a known advisory".
_VULNERABILITY_CATEGORIES: frozenset[str] = frozenset({"vulnerable_dependency"})

#: Symbol change kinds that count as "this declaration changed" for ``symbols_changed``.
#: ``moved`` is excluded: relocating an identical body breaks nobody, and counting it would
#: make every file split look like a rewrite.
_COUNTED_CHANGE_KINDS: frozenset[str] = frozenset(
    {"added", "removed", "signature_changed", "body_changed"}
)


# ======================================================================================
# Value objects
# ======================================================================================


@dataclass(slots=True)
class SignatureChange:
    """A declaration whose caller-visible contract changed between base and head.

    Built from :class:`codelens_analyzer.git.diff.SymbolChange` by
    :meth:`from_symbol_change` and then enriched by the orchestrator with the caller counts
    the dependency graph knows about -- which is what turns "the signature changed" into
    "the signature changed and four callers were not updated".

    :class:`app.schemas.analysis.SignatureChangeRead` mirrors this shape, and
    ``app.services.risk.engine`` reads :attr:`is_breaking`, :attr:`unupdated_callers` and
    :attr:`caller_count` off it when deciding whether to floor the score.

    Attributes:
        qualified_name: Dotted/slashed name of the declaration.
        file_path: Repository-relative POSIX path it lives in at head.
        old_signature: Rendered signature at the base revision.
        new_signature: Rendered signature at the head revision.
        added_parameters: Parameter names the change introduced.
        removed_parameters: Parameter names the change removed.
        return_type_changed: The declared return type moved in a non-narrowing way.
        is_breaking: The analyzer classified this change as able to break a caller.
        caller_count: Dependents the graph found for this symbol.
        unupdated_callers: Of those, how many live in files this pull request did not
            touch -- the ones that will actually break.
    """

    qualified_name: str
    file_path: str | None = None
    old_signature: str | None = None
    new_signature: str | None = None
    added_parameters: list[str] = field(default_factory=list)
    removed_parameters: list[str] = field(default_factory=list)
    return_type_changed: bool = False
    is_breaking: bool = False
    caller_count: int = 0
    unupdated_callers: int = 0

    @classmethod
    def from_symbol_change(
        cls,
        change: Any,
        *,
        caller_count: int = 0,
        unupdated_callers: int = 0,
    ) -> SignatureChange:
        """Project a :class:`~codelens_analyzer.git.diff.SymbolChange` onto this shape.

        Args:
            change: The analyzer's symbol change.
            caller_count: Dependents found for the symbol, when known.
            unupdated_callers: Dependents in files this pull request did not touch.

        Returns:
            The projected signature change.
        """
        return cls(
            qualified_name=str(getattr(change, "qualified_name", "") or ""),
            file_path=str(getattr(change, "file_path", "") or "") or None,
            old_signature=getattr(change, "old_signature", None),
            new_signature=getattr(change, "new_signature", None),
            added_parameters=list(getattr(change, "added_parameters", ()) or ()),
            removed_parameters=list(getattr(change, "removed_parameters", ()) or ()),
            return_type_changed=bool(getattr(change, "return_type_changed", False)),
            is_breaking=bool(getattr(change, "is_breaking", False)),
            caller_count=max(int(caller_count), 0),
            unupdated_callers=max(int(unupdated_callers), 0),
        )

    @property
    def node_id(self) -> str:
        """Graph node id of the declaration (``"{file_path}::{qualified_name}"``)."""
        return f"{self.file_path or ''}::{self.qualified_name}"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable view, suitable for a JSONB column."""
        return dataclasses.asdict(self)


@dataclass(slots=True)
class ChangedSymbolMetric:
    """One changed declaration with the numbers the risk engine needs about it.

    Field names are chosen to match the aliases
    :func:`app.services.risk.rules.normalise_changed_symbols` looks for, so a list of these
    can be passed straight to ``complexity_findings`` without translation.

    Attributes:
        qualified_name: Dotted/slashed name of the declaration.
        file_path: Repository-relative POSIX path.
        line: 1-based declaration line at head, when known.
        complexity: Cyclomatic complexity at the head revision.
        complexity_before: Cyclomatic complexity at the base revision (``0`` when the
            symbol is new or the baseline had no metric for it).
        fan_in: Number of resolved dependents of the symbol at head.
        symbol_type: ``app.models.enums.SymbolType`` value.
        change_type: ``app.models.enums.ChangeType`` value, when known.
        is_test: Whether the declaration is itself test code.
    """

    qualified_name: str
    file_path: str = ""
    line: int | None = None
    complexity: int = 0
    complexity_before: int = 0
    fan_in: int = 0
    symbol_type: str = ""
    change_type: str = ""
    is_test: bool = False

    @property
    def complexity_delta(self) -> int:
        """Branches this pull request added to (or removed from) the declaration."""
        return int(self.complexity) - int(self.complexity_before)

    @property
    def node_id(self) -> str:
        """Graph node id of the declaration (``"{file_path}::{qualified_name}"``)."""
        return f"{self.file_path}::{self.qualified_name}"


@dataclass(slots=True)
class AnalysisSignals:
    """The complete deterministic evidence bundle for one pull request.

    This is the **only** input to :class:`app.services.risk.engine.RiskEngine` and the only
    thing persisted in ``pr_analyses.signals``. Everything here is a plain int, float, str
    or list of those, so ``dataclasses.asdict`` produces a JSONB-ready payload and
    ``codelens_ml.features.features_from_signals`` can read it without importing ``app``.

    The field block below is normative (build-contract section 8); the extras after it are
    additive, documented, and consumed only by the ML feature bridge and the diagnostics
    surface -- ``SignalsRead`` is declared ``extra="allow"`` precisely so they survive a
    round trip through the database.
    """

    # -- diff: how much moved (source: DiffAnalysis / DiffResult) ---------------------
    files_changed: int = 0
    lines_added: int = 0
    lines_removed: int = 0
    symbols_changed: int = 0
    # -- graph: how far the change reaches (source: ImpactResult) ---------------------
    symbols_affected: int = 0
    direct_dependents: int = 0
    indirect_dependents: int = 0
    apis_affected: int = 0
    tests_affected: int = 0
    # -- tests: what the change is covered by (source: TestAnalysis / DiffAnalysis) ---
    tests_changed: int = 0
    # -- complexity: how hard the changed code is (source: symbol_metrics rows) -------
    max_complexity: int = 0
    avg_complexity: float = 0.0
    complexity_delta: int = 0
    max_fan_in: int = 0
    cycles_touched: int = 0
    # -- history: what git says about the touched files (source: file_metrics/churn) --
    churn_score: float = 0.0
    hotspot_score: float = 0.0
    # -- tests, continued (source: TestAnalysis) --------------------------------------
    test_coverage_ratio: float = 0.0
    missing_test_symbols: list[str] = field(default_factory=list)
    # -- security: tool output on the diff (source: StaticAnalysisResult) -------------
    security_findings: int = 0
    critical_security_findings: int = 0
    vulnerable_dependencies: int = 0
    # -- breaking changes (source: DiffAnalysis enriched from ImpactResult) -----------
    signature_changes: list[SignatureChange] = field(default_factory=list)
    deleted_public_symbols: list[str] = field(default_factory=list)
    # -- composite (source: ImpactResult) ---------------------------------------------
    blast_radius: int = 0

    # -- documented extras -------------------------------------------------------------
    #: Tool name -> why it produced no verdict (build-contract section 15). Stored as the
    #: full mapping so the reason survives into ``pr_analyses.signals["tools_skipped"]``.
    tools_skipped: dict[str, str] = field(default_factory=dict)
    #: Commits touching the changed files in the last 30 / 90 days (``file_metrics``).
    churn_30d: int = 0
    churn_90d: int = 0
    #: Distinct authors of the changed files, for the ML model's ownership feature.
    author_count: int = 0
    #: ``path -> changed lines``, the distribution the ML model turns into diff entropy.
    per_file_changes: dict[str, int] = field(default_factory=dict)

    @property
    def lines_changed(self) -> int:
        """Total churn of this diff (``lines_added + lines_removed``)."""
        return int(self.lines_added) + int(self.lines_removed)

    @property
    def breaking_changes(self) -> list[SignatureChange]:
        """The signature changes the analyzer classified as breaking."""
        return [change for change in self.signature_changes if change.is_breaking]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable payload for ``pr_analyses.signals``.

        Nested :class:`SignatureChange` values become plain dicts, so the result can be
        handed to SQLAlchemy's JSONB serialiser and read back with
        :class:`app.schemas.analysis.SignalsRead`.
        """
        return dataclasses.asdict(self)


# ======================================================================================
# Assembly helpers
# ======================================================================================


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    """Clamp ``value`` into ``[low, high]``, mapping NaN/inf onto ``low``."""
    number = float(value)
    if not math.isfinite(number):
        return low
    return min(max(number, low), high)


def _commit_count(entry: Any) -> float:
    """Read a commit count out of a churn entry, whatever shape it arrived in.

    Accepts a bare number, a :class:`codelens_analyzer.git.history.ChurnStats`, a
    ``FileMetrics`` row or a mapping with any of the usual keys.
    """
    if entry is None or isinstance(entry, bool):
        return 0.0
    if isinstance(entry, (int, float)):
        return float(entry)
    for name in ("commits", "commit_count", "churn_90d", "churn_30d", "churn"):
        value = entry.get(name) if isinstance(entry, Mapping) else getattr(entry, name, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return 0.0


def _score_of(entry: Any) -> float | None:
    """Read a ``0..100`` hotspot score out of a number, mapping or ``FileMetrics`` row."""
    if entry is None or isinstance(entry, bool):
        return None
    if isinstance(entry, (int, float)):
        return float(entry)
    for name in ("hotspot_score", "score", "value"):
        value = entry.get(name) if isinstance(entry, Mapping) else getattr(entry, name, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _relative_churn(churn: Mapping[str, Any] | None, paths: Sequence[str]) -> float:
    """Score how churn-prone the touched files are, relative to the repository.

    Both the changed files' mean commit count and the repository maximum are compressed
    with ``log1p`` before the ratio is taken: commit counts are heavy-tailed, and one
    generated file with 900 commits would otherwise flatten every real file to zero.

    Returns:
        ``0..100``. ``0`` when no history is available -- which is the correct answer for
        a shallow clone, not a reason to fail.
    """
    if not churn or not paths:
        return 0.0
    touched = [value for value in (_commit_count(churn.get(path)) for path in paths) if value > 0]
    if not touched:
        return 0.0
    repository_max = max((_commit_count(value) for value in churn.values()), default=0.0)
    if repository_max <= 0.0:
        return 0.0
    mean_touched = sum(touched) / len(touched)
    return round(_clamp(100.0 * math.log1p(mean_touched) / math.log1p(repository_max)), 3)


def _peak_hotspot(hotspots: Mapping[str, Any] | None, paths: Sequence[str]) -> float:
    """Return the worst hotspot score among the touched files.

    The *maximum* rather than the mean: a pull request that touches one notorious file and
    nine trivial ones is as dangerous as the notorious file, and averaging would hide it.
    """
    if not hotspots or not paths:
        return 0.0
    scores = [score for score in (_score_of(hotspots.get(path)) for path in paths) if score]
    return round(_clamp(max(scores, default=0.0)), 3)


def _cycles_touched(cycles: Iterable[Sequence[str]] | None, changed_node_ids: set[str]) -> int:
    """Count dependency cycles that contain at least one changed node."""
    if not cycles or not changed_node_ids:
        return 0
    return sum(1 for cycle in cycles if any(str(node) in changed_node_ids for node in cycle))


def _complexity_stats(metrics: Sequence[ChangedSymbolMetric]) -> tuple[int, float, int, int]:
    """Return ``(max_complexity, avg_complexity, complexity_delta, max_fan_in)``.

    Test declarations are excluded from the complexity aggregates: a long, branchy test is
    a *good* sign, and letting it drive the complexity component would penalise exactly the
    behaviour the product is trying to encourage.
    """
    considered = [metric for metric in metrics if not metric.is_test]
    if not considered:
        return 0, 0.0, 0, 0
    complexities = [max(int(metric.complexity), 0) for metric in considered]
    return (
        max(complexities),
        round(sum(complexities) / len(complexities), 3),
        sum(metric.complexity_delta for metric in considered),
        max(max(int(metric.fan_in), 0) for metric in considered),
    )


def _security_counts(static_analysis: StaticAnalysisResult | None) -> tuple[int, int, int]:
    """Return ``(security_findings, critical_security_findings, vulnerable_dependencies)``."""
    if static_analysis is None:
        return 0, 0, 0
    total = 0
    critical = 0
    vulnerable = 0
    for finding in getattr(static_analysis, "tool_findings", None) or ():
        category = str(getattr(finding, "category", "") or "")
        if category not in SECURITY_CATEGORIES:
            continue
        total += 1
        if str(getattr(finding, "severity", "") or "") == "critical":
            critical += 1
        if category in _VULNERABILITY_CATEGORIES:
            vulnerable += 1
    return total, critical, vulnerable


def _changed_node_ids(diff: DiffAnalysis, metrics: Sequence[ChangedSymbolMetric]) -> set[str]:
    """Collect the graph node ids of everything this pull request changed."""
    ids = {str(getattr(change, "node_id", "") or "") for change in diff.changed_symbols}
    ids.update(metric.node_id for metric in metrics if metric.qualified_name)
    ids.discard("")
    ids.discard("::")
    return ids


# ======================================================================================
# Assembly
# ======================================================================================


def build_signals(
    diff: DiffAnalysis,
    *,
    impact: ImpactResult | None = None,
    tests: TestAnalysis | None = None,
    static_analysis: StaticAnalysisResult | None = None,
    changed_metrics: Sequence[ChangedSymbolMetric] = (),
    churn: Mapping[str, Any] | None = None,
    hotspots: Mapping[str, Any] | None = None,
    caller_counts: Mapping[str, int] | None = None,
    unupdated_callers: Mapping[str, int] | None = None,
    cycles: Iterable[Sequence[str]] | None = None,
    author_count: int = 0,
    churn_30d: int = 0,
    churn_90d: int = 0,
) -> AnalysisSignals:
    """Assemble the evidence bundle for one pull request.

    Pure: no session, no filesystem, no network. Every returned field is a function of the
    arguments alone, which is what makes the risk score reproducible from
    ``pr_analyses.signals`` months later (ADR-0008).

    Args:
        diff: The diff analysis -- supplies the size of the change, the changed
            declarations, the breaking signature changes and the deleted public symbols.
        impact: The graph traversal -- supplies dependents, endpoints, affected tests and
            the blast radius. ``None`` means the traversal did not run, and every reach
            signal is reported as zero rather than guessed.
        tests: The inferred test linkage -- supplies the coverage ratio and the changed
            declarations that no test reaches. See
            :mod:`app.services.analysis.test_analysis`: this is *inferred* linkage, never
            measured coverage (ADR-0013).
        static_analysis: The tool pass over the diff -- supplies the security counters and
            the tools that were skipped.
        changed_metrics: One :class:`ChangedSymbolMetric` per changed declaration, from the
            head snapshot's ``symbol_metrics`` rows joined against the base revision's.
        churn: ``path -> commit count`` (or ``ChurnStats``) for the **whole repository**,
            so the touched files can be scored relative to it.
        hotspots: ``path -> hotspot score (0..100)`` from ``file_metrics``.
        caller_counts: ``qualified_name -> dependents``, for the signature changes.
        unupdated_callers: ``qualified_name -> dependents in files this PR did not touch``.
        cycles: Dependency cycles at head, as lists of node ids. Defaults to the cycles
            carried on ``impact``.
        author_count: Distinct authors of the touched files (ML feature only).
        churn_30d: Commits touching the changed files in the last 30 days (ML feature only).
        churn_90d: Commits touching the changed files in the last 90 days (ML feature only).

    Returns:
        A fully populated :class:`AnalysisSignals`.
    """
    diff_result = diff.diff
    changed_files = list(diff.changed_files)
    changed_lines = diff.changed_lines

    # -- change size: straight off the diff --------------------------------------------
    files_changed = len(diff_result.files) if diff_result is not None else len(changed_files)
    lines_added = int(getattr(diff_result, "additions", 0) or 0)
    lines_removed = int(getattr(diff_result, "deletions", 0) or 0)
    symbols_changed = sum(
        1
        for change in diff.changed_symbols
        if str(getattr(change, "change_kind", "")) in _COUNTED_CHANGE_KINDS
    )

    # -- reach: the recursive CTE traversal, or nothing when it did not run -------------
    direct = int(getattr(impact, "direct_dependents", 0) or 0)
    indirect = int(getattr(impact, "indirect_dependents", 0) or 0)
    symbols_affected = int(getattr(impact, "symbols_affected", 0) or 0)
    apis_affected = int(getattr(impact, "apis_affected", 0) or 0)
    tests_affected = int(getattr(impact, "tests_affected", 0) or 0)
    blast_radius = int(getattr(impact, "blast_radius", 0) or 0)
    resolved_cycles = cycles if cycles is not None else getattr(impact, "cycles", None)

    # -- complexity: head symbol_metrics joined against the baseline's ------------------
    max_complexity, avg_complexity, complexity_delta, max_fan_in = _complexity_stats(
        changed_metrics
    )

    # -- tests: inferred linkage, never measured coverage (ADR-0013) --------------------
    coverage_ratio = float(getattr(tests, "coverage_ratio", 0.0) or 0.0)
    missing = [str(name) for name in getattr(tests, "uncovered_symbols", ()) or () if str(name)]

    # -- security: tool findings already filtered to the changed lines -----------------
    security_findings, critical_security, vulnerable = _security_counts(static_analysis)

    # -- breaking changes: the analyzer's classification plus the graph's caller counts -
    callers = caller_counts or {}
    stale = unupdated_callers or {}
    signature_changes = [
        SignatureChange.from_symbol_change(
            change,
            caller_count=int(callers.get(str(getattr(change, "qualified_name", "")), 0) or 0),
            unupdated_callers=int(stale.get(str(getattr(change, "qualified_name", "")), 0) or 0),
        )
        for change in diff.signature_changes
    ]

    signals = AnalysisSignals(
        files_changed=files_changed,
        lines_added=lines_added,
        lines_removed=lines_removed,
        symbols_changed=symbols_changed,
        symbols_affected=symbols_affected,
        direct_dependents=direct,
        indirect_dependents=indirect,
        apis_affected=apis_affected,
        tests_affected=tests_affected,
        tests_changed=len(diff.test_files_changed),
        max_complexity=max_complexity,
        avg_complexity=avg_complexity,
        complexity_delta=complexity_delta,
        max_fan_in=max_fan_in,
        cycles_touched=_cycles_touched(resolved_cycles, _changed_node_ids(diff, changed_metrics)),
        churn_score=_relative_churn(churn, changed_files),
        hotspot_score=_peak_hotspot(hotspots, changed_files),
        test_coverage_ratio=min(max(coverage_ratio, 0.0), 1.0),
        missing_test_symbols=missing,
        security_findings=security_findings,
        critical_security_findings=critical_security,
        vulnerable_dependencies=vulnerable,
        signature_changes=signature_changes,
        deleted_public_symbols=[str(name) for name in diff.deleted_public_symbols if name],
        blast_radius=blast_radius,
        tools_skipped=dict(getattr(static_analysis, "tools_skipped", {}) or {}),
        churn_30d=max(int(churn_30d), 0),
        churn_90d=max(int(churn_90d), 0),
        author_count=max(int(author_count), 0),
        per_file_changes={
            str(path): len(lines) for path, lines in changed_lines.items() if str(path)
        },
    )
    logger.debug(
        "signals.built",
        files_changed=signals.files_changed,
        symbols_changed=signals.symbols_changed,
        symbols_affected=signals.symbols_affected,
        blast_radius=signals.blast_radius,
        breaking=len(signals.breaking_changes),
        tools_skipped=sorted(signals.tools_skipped),
    )
    return signals
