"""The deterministic risk engine — CodeLens' source of truth for "how risky is this PR?".

This engine runs **before** the LLM and is the product's actual answer (ADR-0008). The
model that runs afterwards explains and prioritises what this file decided; it never
authors the verdict. Everything here is arithmetic over
:class:`~app.services.analysis.signals.AnalysisSignals`, so a score can always be
reproduced from the persisted signals and defended line by line to the author of the
pull request.

Why log-scaled saturation
-------------------------
Every count-like signal is turned into a ``0..100`` sub-score with

    ``100 * log1p(x) / log1p(SATURATION[x])``

rather than the obvious ``100 * x / SATURATION[x]``. A linear ratio makes the scale
useless in exactly the situation where it matters most. Suppose lines-changed saturates
at 800: a 2 000-line dependency-bump PR pins that component at 100, and so does a
1 200-line one, and so does an 800-line one — three very different changes collapse into
one value, while the difference between a 5-line change and a 60-line change (the range
almost every real PR lives in) barely registers at 0.6 vs 7.5 points.

The log curve inverts that. The first units of a signal move the score sharply and the
hundredth barely moves it, so the resolution sits where the pull requests are. With the
same saturation point, 5 lines scores 26.8, 60 lines 61.4 and 800 lines 100 — the scale
discriminates across the whole realistic range and still has a ceiling. The identical
argument applies to dependents and fan-in, which are heavy-tailed for the same reason
that file churn is: a handful of hub symbols dwarf everything else, and without
compression they would flatten every other repository signal to nearly zero.

Signals that arrive **already normalised** to ``0..100`` (churn and hotspot scores, the
coverage gap) are exempt and only clamped — see
:data:`~app.services.risk.weights.LINEAR_SIGNALS`.

Reading the output
------------------
:meth:`RiskEngine.score` returns a :class:`~app.schemas.analysis.RiskBreakdown` whose
``explanations`` map carries one human sentence per component, each naming the actual
numbers that produced it ("4 direct and 17 indirect dependents ... 2 API endpoints
affected"), plus entries for the deterministic total, any ML blend, and any hard
override that fired. That map is what the check-run summary and the dashboard render, so
a reviewer never sees a bare number they cannot interrogate.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger
from app.schemas.analysis import RiskBreakdown
from app.services.risk.weights import (
    COMPONENTS,
    DEFAULT_THRESHOLDS,
    DEFAULT_WEIGHTS,
    SATURATION,
    level_for_score,
    normalise_thresholds,
    normalise_weights,
    saturate,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.analysis.signals import AnalysisSignals

__all__ = [
    "CHANGE_SIZE_WEIGHTS",
    "CHURN_WEIGHTS",
    "COMPLEXITY_WEIGHTS",
    "CRITICAL_SECURITY_FLOOR",
    "DEPENDENCY_IMPACT_WEIGHTS",
    "ML_BLEND_WEIGHT",
    "ML_MAX_SHIFT",
    "NO_TESTS_FLOOR",
    "SECURITY_WEIGHTS",
    "TEST_COVERAGE_WEIGHTS",
    "ComponentScore",
    "RiskEngine",
    "score_signals",
]

logger = get_logger(__name__)


# ======================================================================================
# Sub-weights — how the raw signals combine *within* one component
# ======================================================================================
#
# Each mapping sums to 1.0, so every component stays on a 0..100 scale no matter how
# many signals feed it. These are engine internals; the six *component* weights that the
# product exposes for tuning live in `weights.py`.

#: What a change reaches. API endpoints are weighted close to the transitive dependent
#: count on purpose: an affected endpoint is risk that escapes the repository.
DEPENDENCY_IMPACT_WEIGHTS: dict[str, float] = {
    "indirect_dependents": 0.30,
    "apis_affected": 0.25,
    "direct_dependents": 0.20,
    "blast_radius": 0.15,
    "max_fan_in": 0.05,
    "cycles_touched": 0.05,
}

#: How hard the changed code is to reason about. The peak dominates the average because
#: one 40-branch function is worse than twelve 6-branch ones.
COMPLEXITY_WEIGHTS: dict[str, float] = {
    "max_complexity": 0.45,
    "complexity_delta": 0.30,
    "avg_complexity": 0.25,
}

#: How much moved. Lines dominate, but a 20-line change spread over 18 files is its own
#: kind of hard to review, which is why files and symbols carry real weight.
CHANGE_SIZE_WEIGHTS: dict[str, float] = {
    "lines_changed": 0.50,
    "files_changed": 0.30,
    "symbols_changed": 0.20,
}

#: What history says about the touched files. Churn and hotspot ranking are two views of
#: the same evidence, so they split the component evenly.
CHURN_WEIGHTS: dict[str, float] = {
    "churn_score": 0.50,
    "hotspot_score": 0.50,
}

#: The *inverted* component: this measures the absence of tests, so a well-tested PR
#: scores near zero and drags the total down.
TEST_COVERAGE_WEIGHTS: dict[str, float] = {
    "coverage_gap": 0.45,
    "test_gap_ratio": 0.30,
    "missing_test_symbols": 0.25,
}

#: Security evidence from the static-analysis tools and dependency audits.
SECURITY_WEIGHTS: dict[str, float] = {
    "weighted_security_findings": 0.55,
    "vulnerable_dependencies": 0.30,
    "critical_security_findings": 0.15,
}

#: Extra weight a critical security finding carries on top of being counted once in
#: ``security_findings``, giving it an effective weight of 3 ordinary findings.
CRITICAL_FINDING_EXTRA_WEIGHT: float = 2.0

#: Any critical security finding forces the security component to at least this value.
#: A single confirmed RCE must not be averaged away by a tidy, well-tested diff.
CRITICAL_SECURITY_FLOOR: float = 60.0

#: A pull request that changes code and touches no test at all cannot score below this
#: on the test component, whatever the historical coverage ratio says.
NO_TESTS_FLOOR: float = 60.0

#: Discount applied to the complexity component when the PR *reduces* complexity. A
#: refactor that removes branches from a hairy function is touching complex code for the
#: right reason and should not be scored as if it added the mess.
SIMPLIFICATION_RELIEF: float = 0.85

#: Weight given to the ML defect probability when one is available.
ML_BLEND_WEIGHT: float = 0.30

#: Hard cap, in score points, on how far the ML model may move the deterministic score.
#:
#: The deterministic score is explainable by construction — every point traces to a named
#: signal with a number attached, and that is the whole product promise (ADR-0008). A
#: gradient-boosted tree ensemble is not explainable in a PR comment. So the model is
#: allowed to *rank* — to separate two changes the rules score identically — but never to
#: *decide*. Twenty points is at most one band: the model can push a borderline MEDIUM
#: into HIGH, and can never turn a LOW deterministic score into a CRITICAL verdict that
#: no one can justify to the author. If the model and the rules disagree by more than
#: that, the rules win and the disagreement is recorded in ``explanations``.
ML_MAX_SHIFT: float = 20.0

#: Number of decimal places every emitted score is rounded to (stable JSONB round-trips).
_ROUNDING: int = 2


# ======================================================================================
# Defensive signal access
# ======================================================================================
#
# The engine reads its inputs through these helpers rather than by direct attribute
# access. `AnalysisSignals` is the declared input, but the same object is also rebuilt
# from `pr_analyses.signals` JSONB (as `SignalsRead`, or as a bare dict) when an analysis
# is re-scored or replayed, and JSONB round-trips turn ints into strings often enough to
# matter. A missing or unparseable signal contributes zero instead of raising: a risk
# score that fails to compute is strictly worse than one computed from what is known.


def _raw(signals: Any, name: str) -> Any:
    """Read one signal from a dataclass, a Pydantic model or a plain mapping."""
    if isinstance(signals, Mapping):
        return signals.get(name)
    return getattr(signals, name, None)


def _num(signals: Any, name: str, default: float = 0.0) -> float:
    """Read a signal as a finite, non-negative float."""
    value = _raw(signals, name)
    if value is None or isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def _count(signals: Any, name: str) -> int:
    """Read a signal as a non-negative integer count."""
    return int(max(_num(signals, name), 0.0))


def _seq(signals: Any, name: str) -> list[Any]:
    """Read a signal as a list, tolerating ``None`` and non-sequence values."""
    value = _raw(signals, name)
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, (str, bytes, Mapping)):
        return [value]
    if isinstance(value, Sequence):
        return list(value)
    return [value]


def _attr(obj: Any, names: Sequence[str]) -> Any:
    """Return the first present attribute/key from ``names`` on ``obj``."""
    for name in names:
        if isinstance(obj, Mapping):
            if name in obj:
                return obj[name]
            continue
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _blend(parts: Mapping[str, float], sub_weights: Mapping[str, float]) -> float:
    """Weighted mean of ``0..100`` sub-scores, clamped back into ``0..100``."""
    total_weight = math.fsum(sub_weights.values())
    if total_weight <= 0.0:  # pragma: no cover - constants are validated above
        return 0.0
    weighted = math.fsum(parts.get(name, 0.0) * weight for name, weight in sub_weights.items())
    return min(max(weighted / total_weight, 0.0), 100.0)


def _plural(count: float, singular: str, plural: str | None = None) -> str:
    """Render ``count`` with the right noun form, e.g. ``"1 file"`` / ``"7 files"``."""
    word = singular if abs(count - 1.0) < 1e-9 else (plural or f"{singular}s")
    rendered = f"{count:g}" if isinstance(count, float) and count % 1 else f"{int(count)}"
    return f"{rendered} {word}"


# ======================================================================================
# Component result
# ======================================================================================


@dataclass(frozen=True, slots=True)
class ComponentScore:
    """One weighted component of the risk score, with the evidence that produced it.

    Attributes:
        name: The component key, one of
            :data:`~app.services.risk.weights.COMPONENTS`.
        value: The component score in ``0.0..100.0``.
        explanation: A one-sentence human rationale naming the real numbers behind
            :attr:`value`. Rendered verbatim in the GitHub check-run summary.
        parts: The ``0..100`` sub-scores this component was blended from, keyed by signal
            name. Exposed for tests and for debugging a surprising score.
    """

    name: str
    value: float
    explanation: str
    parts: dict[str, float] = field(default_factory=dict)

    def __float__(self) -> float:
        """Return :attr:`value`, so a component can be used directly as a number."""
        return self.value


# ======================================================================================
# The engine
# ======================================================================================


class RiskEngine:
    """Turns :class:`AnalysisSignals` into an explainable ``0..100`` risk score.

    The engine is stateless and cheap to construct; a worker may build one per analysis
    or keep a module-level instance. ``saturation`` exists so tests (and, later, a
    per-tenant calibration job) can move the tuning points without touching the code.

    Example::

        engine = RiskEngine()
        breakdown = engine.score(signals, weights, thresholds, ml_probability=0.62)
        print(breakdown.total, breakdown.level, breakdown.explanations["dependency_impact"])
    """

    def __init__(self, *, saturation: Mapping[str, float] | None = None) -> None:
        """Build an engine.

        Args:
            saturation: Override for :data:`~app.services.risk.weights.SATURATION` — the
                value of each raw signal that maps to a sub-score of 100.
        """
        self.saturation: dict[str, float] = dict(saturation) if saturation else dict(SATURATION)

    # -- component: dependency impact --------------------------------------------------

    def dependency_impact(self, signals: AnalysisSignals) -> ComponentScore:
        """Score what the change *reaches*: dependents, endpoints, blast radius, cycles.

        This is the component the whole product exists for. A three-line edit to a
        function forty modules call is more dangerous than a 600-line change to a leaf,
        and only a resolved dependency graph can tell the two apart.

        Args:
            signals: The deterministic evidence bundle for this pull request.

        Returns:
            A :class:`ComponentScore` whose ``value`` is in ``0..100``.
        """
        direct = _count(signals, "direct_dependents")
        indirect = _count(signals, "indirect_dependents")
        apis = _count(signals, "apis_affected")
        blast = _count(signals, "blast_radius")
        fan_in = _count(signals, "max_fan_in")
        cycles = _count(signals, "cycles_touched")
        affected = _count(signals, "symbols_affected")

        parts = {
            "direct_dependents": self._saturate(direct, "direct_dependents"),
            "indirect_dependents": self._saturate(indirect, "indirect_dependents"),
            "apis_affected": self._saturate(apis, "apis_affected"),
            "blast_radius": self._saturate(blast, "blast_radius"),
            "max_fan_in": self._saturate(fan_in, "max_fan_in"),
            "cycles_touched": self._saturate(cycles, "cycles_touched"),
        }
        value = _blend(parts, DEPENDENCY_IMPACT_WEIGHTS)

        if not (direct or indirect or apis or blast):
            explanation = "Nothing outside the changed files depends on this change."
        else:
            clauses = [
                f"{_plural(direct, 'direct dependent')} and "
                f"{_plural(indirect, 'indirect dependent')}",
                f"{_plural(affected, 'symbol')} affected in total (blast radius {blast})",
            ]
            if apis:
                clauses.append(f"{_plural(apis, 'API endpoint')} affected")
            if fan_in:
                clauses.append(f"peak fan-in {fan_in}")
            if cycles:
                clauses.append(f"{_plural(cycles, 'dependency cycle')} touched")
            explanation = "; ".join(clauses) + "."
            explanation = explanation[0].upper() + explanation[1:]

        return ComponentScore("dependency_impact", value, explanation, parts)

    # -- component: complexity ---------------------------------------------------------

    def complexity(self, signals: AnalysisSignals) -> ComponentScore:
        """Score how hard the changed code is to reason about.

        Uses the peak and mean cyclomatic complexity of the changed symbols plus
        ``complexity_delta``. A change that *raises* complexity scores higher than one
        that merely touches already-complex code, and a change that lowers it earns a
        :data:`SIMPLIFICATION_RELIEF` discount — refactoring a hairy function is the
        behaviour we want to reward, not penalise.

        Args:
            signals: The deterministic evidence bundle for this pull request.

        Returns:
            A :class:`ComponentScore` whose ``value`` is in ``0..100``.
        """
        peak = _count(signals, "max_complexity")
        average = _num(signals, "avg_complexity")
        delta = int(_num(signals, "complexity_delta"))
        changed = _count(signals, "symbols_changed")

        parts = {
            "max_complexity": self._saturate(peak, "max_complexity"),
            "avg_complexity": self._saturate(average, "avg_complexity"),
            # Only *added* complexity is charged here; a reduction is credited below.
            "complexity_delta": self._saturate(max(delta, 0), "complexity_delta"),
        }
        value = _blend(parts, COMPLEXITY_WEIGHTS)
        if delta < 0:
            value *= SIMPLIFICATION_RELIEF

        if peak == 0 and changed == 0:
            explanation = "No code symbols changed, so there is no complexity to assess."
        else:
            if delta > 0:
                movement = f"this change adds {_plural(delta, 'branch', 'branches')}"
            elif delta < 0:
                movement = (
                    f"this change removes {_plural(-delta, 'branch', 'branches')} "
                    f"(scored {int((1 - SIMPLIFICATION_RELIEF) * 100)}% lower as a simplification)"
                )
            else:
                movement = "complexity is unchanged"
            explanation = (
                f"Peak cyclomatic complexity {peak} across "
                f"{_plural(changed, 'changed symbol')} (average {average:.1f}); {movement}."
            )

        return ComponentScore("complexity", value, explanation, parts)

    # -- component: change size --------------------------------------------------------

    def change_size(self, signals: AnalysisSignals) -> ComponentScore:
        """Score the raw size of the diff: lines, files and symbols touched.

        Deliberately the *third*-heaviest component. Size correlates with review effort,
        not with danger — a large mechanical rename is safer than a small change to a
        hub — so it informs the score without dominating it.

        Args:
            signals: The deterministic evidence bundle for this pull request.

        Returns:
            A :class:`ComponentScore` whose ``value`` is in ``0..100``.
        """
        added = _count(signals, "lines_added")
        removed = _count(signals, "lines_removed")
        files = _count(signals, "files_changed")
        symbols = _count(signals, "symbols_changed")
        lines = added + removed

        parts = {
            "lines_changed": self._saturate(lines, "lines_changed"),
            "files_changed": self._saturate(files, "files_changed"),
            "symbols_changed": self._saturate(symbols, "symbols_changed"),
        }
        value = _blend(parts, CHANGE_SIZE_WEIGHTS)

        explanation = (
            f"{_plural(lines, 'line')} changed (+{added}/-{removed}) across "
            f"{_plural(files, 'file')} and {_plural(symbols, 'symbol')}."
        )
        return ComponentScore("change_size", value, explanation, parts)

    # -- component: historical churn ---------------------------------------------------

    def historical_churn(self, signals: AnalysisSignals) -> ComponentScore:
        """Score what git history says about the files this PR touches.

        Both inputs arrive pre-normalised to ``0..100`` by the analyzer's hotspot
        metrics, so they are clamped rather than log-compressed (see
        :data:`~app.services.risk.weights.LINEAR_SIGNALS`).

        Args:
            signals: The deterministic evidence bundle for this pull request.

        Returns:
            A :class:`ComponentScore` whose ``value`` is in ``0..100``.
        """
        churn = _num(signals, "churn_score")
        hotspot = _num(signals, "hotspot_score")

        parts = {
            "churn_score": self._saturate(churn, "churn_score"),
            "hotspot_score": self._saturate(hotspot, "hotspot_score"),
        }
        value = _blend(parts, CHURN_WEIGHTS)

        if churn <= 0.0 and hotspot <= 0.0:
            explanation = (
                "No git history is available for the touched files, so churn adds nothing."
            )
        else:
            explanation = (
                f"The touched files score {churn:.0f}/100 for recent churn and "
                f"{hotspot:.0f}/100 on the hotspot ranking (complexity x change frequency)."
            )
        return ComponentScore("historical_churn", value, explanation, parts)

    # -- component: test coverage ------------------------------------------------------

    def test_coverage(self, signals: AnalysisSignals) -> ComponentScore:
        """Score the *absence* of tests. This component is inverted: high coverage lowers risk.

        Three pieces of evidence combine: the measured coverage ratio of the changed
        code, whether the PR changed any tests at all relative to how much code it
        changed, and how many changed symbols have no associated test. A pull request
        that changes code and adds no tests is floored at :data:`NO_TESTS_FLOOR`, so it
        can never look safe on this axis regardless of the repository's historical
        coverage.

        Args:
            signals: The deterministic evidence bundle for this pull request.

        Returns:
            A :class:`ComponentScore` whose ``value`` is in ``0..100``.
        """
        ratio = min(max(_num(signals, "test_coverage_ratio"), 0.0), 1.0)
        symbols = _count(signals, "symbols_changed")
        tests_changed = _count(signals, "tests_changed")
        missing = _seq(signals, "missing_test_symbols")
        missing_count = len(missing)

        coverage_gap = (1.0 - ratio) * 100.0
        if symbols > 0:
            covered_fraction = min(tests_changed / float(symbols), 1.0)
            test_gap_ratio = (1.0 - covered_fraction) * 100.0
        else:
            test_gap_ratio = 0.0

        parts = {
            "coverage_gap": self._saturate(coverage_gap, "coverage_gap"),
            "test_gap_ratio": self._saturate(test_gap_ratio, "test_gap_ratio"),
            "missing_test_symbols": self._saturate(missing_count, "missing_test_symbols"),
        }

        if symbols == 0 and missing_count == 0:
            return ComponentScore(
                "test_coverage",
                0.0,
                "No code symbols changed, so no tests were expected.",
                parts,
            )

        value = _blend(parts, TEST_COVERAGE_WEIGHTS)
        untested = symbols > 0 and tests_changed == 0
        if untested:
            value = max(value, NO_TESTS_FLOOR)

        clauses = [
            f"{_plural(symbols, 'symbol')} changed with " f"{_plural(tests_changed, 'test change')}"
        ]
        if missing_count:
            clauses.append(f"{_plural(missing_count, 'changed symbol')} with no associated test")
        clauses.append(f"measured coverage of the changed code is {ratio * 100:.0f}%")
        explanation = "; ".join(clauses) + "."
        if untested:
            explanation += (
                f" No test file was touched, so this component is floored "
                f"at {NO_TESTS_FLOOR:.0f}."
            )
        explanation = explanation[0].upper() + explanation[1:]

        return ComponentScore("test_coverage", value, explanation, parts)

    # -- component: security -----------------------------------------------------------

    def security(self, signals: AnalysisSignals) -> ComponentScore:
        """Score security evidence from the static-analysis tools and dependency audits.

        Findings are weighted by severity: a critical counts for
        ``1 + CRITICAL_FINDING_EXTRA_WEIGHT`` ordinary findings, and the presence of any
        critical forces the component to at least :data:`CRITICAL_SECURITY_FLOOR`. One
        confirmed critical must not be averaged away by an otherwise tidy diff.

        Args:
            signals: The deterministic evidence bundle for this pull request.

        Returns:
            A :class:`ComponentScore` whose ``value`` is in ``0..100``.
        """
        findings = _count(signals, "security_findings")
        critical = _count(signals, "critical_security_findings")
        vulnerable = _count(signals, "vulnerable_dependencies")
        # `security_findings` already includes the criticals, so only the *extra* weight
        # is added here rather than counting them twice at full weight.
        weighted = findings + CRITICAL_FINDING_EXTRA_WEIGHT * critical

        parts = {
            "weighted_security_findings": self._saturate(weighted, "weighted_security_findings"),
            "critical_security_findings": self._saturate(critical, "critical_security_findings"),
            "vulnerable_dependencies": self._saturate(vulnerable, "vulnerable_dependencies"),
        }
        value = _blend(parts, SECURITY_WEIGHTS)
        if critical > 0:
            value = max(value, CRITICAL_SECURITY_FLOOR)

        if not (findings or vulnerable):
            explanation = (
                "No security findings on the changed lines and no vulnerable dependencies."
            )
        else:
            clauses = [f"{_plural(findings, 'security finding')} on changed lines"]
            if critical:
                clauses.append(
                    f"{critical} of them critical, which floors this component at "
                    f"{CRITICAL_SECURITY_FLOOR:.0f}"
                )
            if vulnerable:
                clauses.append(
                    _plural(vulnerable, "vulnerable dependency", "vulnerable dependencies")
                )
            explanation = "; ".join(clauses) + "."
            explanation = explanation[0].upper() + explanation[1:]

        return ComponentScore("security", value, explanation, parts)

    # -- scoring -----------------------------------------------------------------------

    def score(
        self,
        signals: AnalysisSignals,
        weights: Mapping[str, float] | None = None,
        thresholds: Mapping[str, Any] | None = None,
        *,
        ml_probability: float | None = None,
    ) -> RiskBreakdown:
        """Score one pull request.

        The pipeline is: six components -> weighted total -> optional ML blend (capped at
        :data:`ML_MAX_SHIFT` points) -> hard overrides -> risk level. Every step that
        moved the number writes a sentence into ``explanations``.

        This method does not raise. A component that fails to compute contributes zero and
        the failure is logged, because an analysis that produces *no* score is worse than
        one that produces a slightly conservative score.

        Args:
            signals: The deterministic evidence bundle
                (``app.services.analysis.signals.AnalysisSignals``). A ``SignalsRead``
                model or a plain mapping with the same keys is also accepted, so a
                persisted analysis can be re-scored from ``pr_analyses.signals``.
            weights: Component weights, normally from
                :func:`~app.services.risk.weights.load_weights`. Defaults to
                :data:`~app.services.risk.weights.DEFAULT_WEIGHTS`; anything passed is
                re-normalised to sum to 1.0.
            thresholds: Risk-level band split; defaults to
                :data:`~app.services.risk.weights.DEFAULT_THRESHOLDS`.
            ml_probability: Defect probability in ``0..1`` from
                :class:`app.services.ml.predictor.DefectPredictor`, or ``None`` when no
                model is available. Blending only happens when this is not ``None``.

        Returns:
            A fully populated :class:`~app.schemas.analysis.RiskBreakdown`.
        """
        resolved_weights = (
            normalise_weights(weights, source="score") if weights else dict(DEFAULT_WEIGHTS)
        )
        resolved_thresholds = (
            normalise_thresholds(thresholds, source="score")
            if thresholds
            else dict(DEFAULT_THRESHOLDS)
        )

        components = self._components(signals)
        explanations = {name: component.explanation for name, component in components.items()}

        deterministic = min(
            max(
                math.fsum(
                    resolved_weights.get(name, 0.0) * components[name].value for name in COMPONENTS
                ),
                0.0,
            ),
            100.0,
        )
        explanations["deterministic_score"] = (
            f"Deterministic weighted score: {deterministic:.1f}/100 "
            f"({self._weight_summary(resolved_weights, components)})."
        )

        total = self._blend_ml(deterministic, ml_probability, explanations)
        total = self._apply_overrides(signals, total, resolved_thresholds, explanations)

        total = round(min(max(total, 0.0), 100.0), _ROUNDING)
        level = level_for_score(total, resolved_thresholds)
        explanations["total"] = (
            f"Overall risk {total:.1f}/100 -> {level.value.upper()} "
            f"(bands: low <= {resolved_thresholds['low']}, "
            f"medium <= {resolved_thresholds['medium']}, "
            f"high <= {resolved_thresholds['high']})."
        )

        logger.debug(
            "risk.scored",
            total=total,
            level=level.value,
            deterministic=round(deterministic, _ROUNDING),
            ml_probability=ml_probability,
            components={name: round(c.value, _ROUNDING) for name, c in components.items()},
        )

        return RiskBreakdown(
            dependency_impact=round(components["dependency_impact"].value, _ROUNDING),
            complexity=round(components["complexity"].value, _ROUNDING),
            change_size=round(components["change_size"].value, _ROUNDING),
            historical_churn=round(components["historical_churn"].value, _ROUNDING),
            test_coverage=round(components["test_coverage"].value, _ROUNDING),
            security=round(components["security"].value, _ROUNDING),
            weights={name: round(resolved_weights[name], 4) for name in COMPONENTS},
            total=total,
            level=level,
            explanations=explanations,
        )

    # -- internals ---------------------------------------------------------------------

    def _saturate(self, value: float, signal: str) -> float:
        """Apply this engine's saturation table to one raw signal."""
        return saturate(value, signal, saturation=self.saturation)

    def _components(self, signals: AnalysisSignals) -> dict[str, ComponentScore]:
        """Compute all six components, isolating a failure to the component that caused it."""
        methods = {
            "dependency_impact": self.dependency_impact,
            "complexity": self.complexity,
            "change_size": self.change_size,
            "historical_churn": self.historical_churn,
            "test_coverage": self.test_coverage,
            "security": self.security,
        }
        results: dict[str, ComponentScore] = {}
        for name, method in methods.items():
            try:
                results[name] = method(signals)
            except Exception:  # noqa: BLE001 - one bad signal must not lose the whole score
                logger.warning("risk.component_failed", component=name, exc_info=True)
                results[name] = ComponentScore(
                    name,
                    0.0,
                    "This component could not be computed from the available signals.",
                    {},
                )
        return results

    @staticmethod
    def _weight_summary(
        weights: Mapping[str, float],
        components: Mapping[str, ComponentScore],
    ) -> str:
        """Render ``"dependency_impact 72.4 x 0.25"`` clauses for the top contributors."""
        contributions = sorted(
            ((name, components[name].value * weights.get(name, 0.0)) for name in COMPONENTS),
            key=lambda item: item[1],
            reverse=True,
        )
        top = [
            f"{name} {components[name].value:.0f} x {weights.get(name, 0.0):.2f}"
            for name, contribution in contributions[:3]
            if contribution > 0.0
        ]
        return ", ".join(top) if top else "every component scored zero"

    def _blend_ml(
        self,
        deterministic: float,
        ml_probability: float | None,
        explanations: dict[str, str],
    ) -> float:
        """Blend in the ML defect probability, capped at :data:`ML_MAX_SHIFT` points."""
        if ml_probability is None:
            return deterministic

        try:
            probability = float(ml_probability)
        except (TypeError, ValueError):
            logger.warning("risk.ml.unusable_probability", value=repr(ml_probability))
            return deterministic
        if not math.isfinite(probability):
            logger.warning("risk.ml.unusable_probability", value=repr(ml_probability))
            return deterministic

        probability = min(max(probability, 0.0), 1.0)
        ml_score = probability * 100.0
        raw = (1.0 - ML_BLEND_WEIGHT) * deterministic + ML_BLEND_WEIGHT * ml_score
        capped = min(max(raw, deterministic - ML_MAX_SHIFT), deterministic + ML_MAX_SHIFT)

        sentence = (
            f"The defect model predicted {probability:.2f} ({ml_score:.1f}/100); blended "
            f"{1 - ML_BLEND_WEIGHT:.0%}/{ML_BLEND_WEIGHT:.0%} with the deterministic "
            f"{deterministic:.1f} gives {capped:.1f}."
        )
        if abs(raw - capped) > 1e-9:
            sentence += (
                f" The blend was clamped to the +/-{ML_MAX_SHIFT:.0f}-point guard rail "
                f"(uncapped: {raw:.1f}) so the score stays explainable from the rules alone."
            )
        explanations["ml_blend"] = sentence
        return capped

    @staticmethod
    def _breaking_changes_with_stale_callers(signals: AnalysisSignals) -> list[Any]:
        """Return breaking signature changes whose callers were (probably) not updated.

        Prefers an explicit unupdated-caller count if the producer supplies one; otherwise
        falls back to "is breaking and has at least one caller", which is the conservative
        reading. :func:`app.services.risk.rules.breaking_change_findings` does the precise,
        caller-by-caller determination against the impact graph and the diff.
        """
        stale: list[Any] = []
        for change in _seq(signals, "signature_changes"):
            if not bool(_attr(change, ("is_breaking",))):
                continue
            explicit = _attr(change, ("unupdated_callers", "stale_callers", "callers_not_updated"))
            if explicit is not None:
                try:
                    if int(explicit) > 0:
                        stale.append(change)
                except (TypeError, ValueError):
                    stale.append(change)
                continue
            try:
                callers = int(_attr(change, ("caller_count",)) or 0)
            except (TypeError, ValueError):
                callers = 0
            if callers > 0:
                stale.append(change)
        return stale

    def _apply_overrides(
        self,
        signals: AnalysisSignals,
        total: float,
        thresholds: Mapping[str, int],
        explanations: dict[str, str],
    ) -> float:
        """Apply the hard floors that no amount of weighting may talk the score out of.

        Two situations are known-bad regardless of how small or tidy the diff is, and both
        raise the score to the bottom of the HIGH band:

        * a breaking signature change whose callers were not updated — the build or the
          runtime is going to break for somebody;
        * a deleted exported symbol that still has live dependents.
        """
        high_floor = float(thresholds["medium"]) + 1.0

        stale = self._breaking_changes_with_stale_callers(signals)
        if stale:
            names = [str(_attr(change, ("qualified_name", "name")) or "?") for change in stale[:3]]
            more = f" (+{len(stale) - 3} more)" if len(stale) > 3 else ""
            raised = total < high_floor
            explanations["breaking_change_override"] = (
                f"{_plural(len(stale), 'breaking signature change')} with callers that were not "
                f"updated: {', '.join(names)}{more}. "
                + (
                    f"Risk floored at {high_floor:.0f} (HIGH)."
                    if raised
                    else f"The score already exceeded the HIGH floor of {high_floor:.0f}."
                )
            )
            total = max(total, high_floor)

        deleted = [str(name) for name in _seq(signals, "deleted_public_symbols") if str(name)]
        live_dependents = _count(signals, "direct_dependents") + _count(
            signals, "indirect_dependents"
        )
        if deleted and live_dependents > 0:
            more = f" (+{len(deleted) - 3} more)" if len(deleted) > 3 else ""
            raised = total < high_floor
            explanations["deleted_symbol_override"] = (
                f"{_plural(len(deleted), 'exported symbol')} removed while "
                f"{_plural(live_dependents, 'dependent')} remain: "
                f"{', '.join(deleted[:3])}{more}. "
                + (
                    f"Risk floored at {high_floor:.0f} (HIGH)."
                    if raised
                    else f"The score already exceeded the HIGH floor of {high_floor:.0f}."
                )
            )
            total = max(total, high_floor)

        return total


def score_signals(
    signals: AnalysisSignals,
    weights: Mapping[str, float] | None = None,
    thresholds: Mapping[str, Any] | None = None,
    *,
    ml_probability: float | None = None,
) -> RiskBreakdown:
    """Score one pull request with a default :class:`RiskEngine`.

    Convenience wrapper for callers that do not need to customise the saturation table.

    Args:
        signals: The deterministic evidence bundle.
        weights: Component weights; defaults to
            :data:`~app.services.risk.weights.DEFAULT_WEIGHTS`.
        thresholds: Risk-level band split; defaults to
            :data:`~app.services.risk.weights.DEFAULT_THRESHOLDS`.
        ml_probability: Optional defect probability in ``0..1``.

    Returns:
        A fully populated :class:`~app.schemas.analysis.RiskBreakdown`.
    """
    return RiskEngine().score(signals, weights, thresholds, ml_probability=ml_probability)
