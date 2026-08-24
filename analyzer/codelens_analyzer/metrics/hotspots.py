from __future__ import annotations

# Hotspot scoring: where complexity and change collide.
#
# A file that is complex but never touched is technical debt you can afford to ignore. A
# file that changes constantly but is trivial is fine. The dangerous file is the one that
# is *both* — every change to it is hard, and changes keep coming. Adding centrality (how
# many symbols depend on it) and historical defects to that pair gives the ranking the
# dashboard plots and the risk engine feeds on.
#
# Normalisation
# -------------
# Complexity and defect counts are min-max normalised: they are already bounded, roughly
# linear quantities, and a file with twice the complexity really is about twice as risky.
#
# Churn and fan-in are min-max normalised **after log1p**, because both are heavy-tailed.
# One generated file with 900 commits, or one `utils.py` with 400 dependants, would
# otherwise push every genuinely busy file into the bottom few percent of the scale and
# flatten the ranking to a single spike. `log1p` keeps the ordering, keeps 0 at 0 (unlike
# a plain log), and compresses the tail so the difference between 5 and 50 commits still
# moves the score.
#
# Every input mapping is read defensively: values may be plain numbers, dictionaries or
# dataclasses (`FileMetrics`, `CouplingMetrics`, ...), and missing files simply score 0 on
# that component instead of raising.
import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..models import FILE_NODE_PREFIX

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_HOTSPOT_WEIGHTS",
    "HOTSPOT_COMPONENTS",
    "HotspotScore",
    "hotspot_matrix",
    "hotspot_score",
    "rank_hotspots",
]

#: Relative importance of the four hotspot components. They sum to 1.0, but any weighting
#: is accepted: the score is divided by the weight total, so custom weights still produce
#: a 0..100 value.
DEFAULT_HOTSPOT_WEIGHTS: dict[str, float] = {
    "complexity": 0.30,
    "churn": 0.30,
    "centrality": 0.25,
    "defects": 0.15,
}

#: Canonical component order, used by the dashboard legend and by tests.
HOTSPOT_COMPONENTS: tuple[str, ...] = ("complexity", "churn", "centrality", "defects")

#: Percentile bands reported in :attr:`HotspotScore.reasons`.
_PERCENTILE_BANDS: tuple[int, ...] = (1, 5, 10, 25)

#: "No limit" sentinel for internal ranking calls.
_UNLIMITED = 1 << 30

#: Attribute/key names searched when a caller passes objects instead of numbers.
_COMPLEXITY_KEYS = ("complexity", "cyclomatic_complexity", "cyclomatic", "max_complexity")
_CHURN_KEYS = ("churn_90d", "churn", "commit_count", "commits", "changes", "count", "churn_30d")
_FAN_IN_KEYS = ("fan_in", "afferent", "dependents", "in_degree")
_DEFECT_KEYS = ("defects", "defect_count", "bug_count", "bugs", "defect_probability", "probability")
_LOC_KEYS = ("loc", "code", "sloc", "lines")
_MI_KEYS = ("maintainability_index", "mi")


@dataclass(slots=True)
class HotspotScore:
    """One file's position in the hotspot ranking.

    Attributes:
        path: Repository-relative POSIX path of the file.
        score: Combined risk in ``0..100``; higher is worse.
        complexity_component: Normalised complexity contribution in ``0..1``.
        churn_component: Normalised (log1p) churn contribution in ``0..1``.
        centrality_component: Normalised (log1p) fan-in contribution in ``0..1``.
        defect_component: Normalised historical/predicted defect contribution in ``0..1``.
        rank: 1-based position in the ranking (``0`` when the score stands alone).
        reasons: Human-readable evidence, ready to paste into a finding or a tooltip.
    """

    path: str
    score: float = 0.0
    complexity_component: float = 0.0
    churn_component: float = 0.0
    centrality_component: float = 0.0
    defect_component: float = 0.0
    rank: int = 0
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable view (matching the ``HotspotRead`` API schema)."""
        return {
            "path": self.path,
            "score": self.score,
            "complexity_component": self.complexity_component,
            "churn_component": self.churn_component,
            "centrality_component": self.centrality_component,
            "defect_component": self.defect_component,
            "rank": self.rank,
            "reasons": list(self.reasons),
        }


# ---------------------------------------------------------------------------
# Defensive value extraction
# ---------------------------------------------------------------------------


def _numeric(value: Any, keys: tuple[str, ...] = ()) -> float:
    """Read a number out of a scalar, a mapping or an object, else ``0.0``."""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, Mapping):
        for key in keys:
            if key in value:
                return _numeric(value[key])
        return 0.0
    for key in keys:
        attribute = getattr(value, key, None)
        if attribute is not None and not callable(attribute):
            return _numeric(attribute)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _normalise_path(path: str) -> str:
    """Strip a ``"file::"`` graph prefix and normalise separators."""
    text = str(path or "").replace("\\", "/").strip()
    if text.startswith(FILE_NODE_PREFIX):
        text = text[len(FILE_NODE_PREFIX) :]
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _rekey(mapping: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return ``mapping`` with normalised file-path keys (``{}`` for ``None``)."""
    if not mapping:
        return {}
    result: dict[str, Any] = {}
    for key, value in mapping.items():
        result[_normalise_path(key)] = value
    return result


def _clamp01(value: float) -> float:
    """Clamp ``value`` into ``0.0..1.0``."""
    if value != value:  # NaN
        return 0.0
    return min(1.0, max(0.0, value))


def _linear_ratio(value: float, maximum: float) -> float:
    """Min-max normalise a bounded quantity against ``maximum``."""
    if maximum <= 0:
        return 0.0
    return _clamp01(max(0.0, value) / maximum)


def _log_ratio(value: float, maximum: float) -> float:
    """Min-max normalise a heavy-tailed quantity on a ``log1p`` scale.

    ``log1p`` maps 0 to 0 and grows slowly, so one 900-commit outlier no longer squashes
    every other file into the bottom of the range.
    """
    if maximum <= 0:
        return 0.0
    denominator = math.log1p(maximum)
    if denominator <= 0:
        return 0.0
    return _clamp01(math.log1p(max(0.0, value)) / denominator)


def _weight(weights: Mapping[str, float] | None, name: str) -> float:
    """Return one component weight, falling back to the default."""
    if weights is None:
        return float(DEFAULT_HOTSPOT_WEIGHTS[name])
    try:
        return max(0.0, float(weights.get(name, DEFAULT_HOTSPOT_WEIGHTS[name])))
    except (TypeError, ValueError):
        return float(DEFAULT_HOTSPOT_WEIGHTS[name])


def _components(
    *,
    complexity: float,
    churn: float,
    fan_in: float,
    defects: float,
    max_complexity: float,
    max_churn: float,
    max_fan_in: float,
    max_defects: float,
) -> tuple[float, float, float, float]:
    """Return the four normalised components in :data:`HOTSPOT_COMPONENTS` order."""
    return (
        _linear_ratio(complexity, max_complexity),
        _log_ratio(churn, max_churn),
        _log_ratio(fan_in, max_fan_in),
        _linear_ratio(defects, max_defects),
    )


def _combine(components: tuple[float, float, float, float], weights: Mapping[str, float]) -> float:
    """Weight the four components and scale the result to ``0..100``."""
    values = dict(zip(HOTSPOT_COMPONENTS, components, strict=True))
    resolved = {name: _weight(weights, name) for name in HOTSPOT_COMPONENTS}
    total_weight = sum(resolved.values())
    if total_weight <= 0:
        return 0.0
    weighted = sum(values[name] * resolved[name] for name in HOTSPOT_COMPONENTS)
    return round(_clamp01(weighted / total_weight) * 100.0, 2)


def hotspot_score(
    *,
    complexity: float,
    churn: float,
    fan_in: float,
    defects: float,
    max_complexity: float,
    max_churn: float,
    max_fan_in: float,
    max_defects: float,
    weights: Mapping[str, float] = DEFAULT_HOTSPOT_WEIGHTS,
) -> float:
    """Combine complexity, churn, centrality and defects into a ``0..100`` risk score.

    Each component is normalised against the repository-wide maximum passed in, so the
    score is a *relative* ranking signal: the worst file in a repository approaches 100
    and an untouched, simple, unreferenced file scores 0.

    Complexity and defects are normalised linearly. Churn and fan-in are normalised on a
    ``log1p`` scale (see the module docstring): both are heavy-tailed, and a single
    outlier — a generated file with hundreds of commits, or a `utils` module with hundreds
    of dependants — would otherwise flatten every other file to near zero.

    Args:
        complexity: Aggregate cyclomatic complexity of the file.
        churn: Number of commits touching the file in the analysis window.
        fan_in: Number of distinct dependants (graph centrality).
        defects: Historical defect-fix count, or a predicted probability.
        max_complexity: Repository maximum complexity (``<= 0`` zeroes the component).
        max_churn: Repository maximum churn.
        max_fan_in: Repository maximum fan-in.
        max_defects: Repository maximum defect count/probability.
        weights: Component weights; defaults to :data:`DEFAULT_HOTSPOT_WEIGHTS`
            (complexity .30, churn .30, centrality .25, defects .15). Any weighting works —
            the weighted sum is divided by the weight total.

    Returns:
        A float in ``0.0..100.0`` rounded to two decimals.
    """
    components = _components(
        complexity=_numeric(complexity),
        churn=_numeric(churn),
        fan_in=_numeric(fan_in),
        defects=_numeric(defects),
        max_complexity=_numeric(max_complexity),
        max_churn=_numeric(max_churn),
        max_fan_in=_numeric(max_fan_in),
        max_defects=_numeric(max_defects),
    )
    return _combine(components, weights or DEFAULT_HOTSPOT_WEIGHTS)


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def _percentile_band(value: float, sorted_desc: list[float]) -> int | None:
    """Return the tightest band (1/5/10/25 %) ``value`` falls into, else ``None``."""
    if value <= 0 or not sorted_desc:
        return None
    better = sum(1 for other in sorted_desc if other > value)
    percentile = (better / len(sorted_desc)) * 100.0
    for band in _PERCENTILE_BANDS:
        if percentile < band:
            return band
    return None


def _defect_reason(defects: float) -> str | None:
    """Render the defect component as prose (count or predicted probability)."""
    if defects <= 0:
        return None
    if defects >= 1:
        count = int(round(defects))
        return f"{count} recent defect fix{'es' if count != 1 else ''}"
    return f"predicted defect risk {defects:.0%}"


def _build_reasons(
    *,
    complexity: float,
    churn: float,
    fan_in: float,
    defects: float,
    loc: float,
    maintainability: float | None,
    complexity_distribution: list[float],
    churn_window_days: int,
) -> list[str]:
    """Assemble the human-readable evidence behind one hotspot score."""
    reasons: list[str] = []
    if complexity > 0:
        band = _percentile_band(complexity, complexity_distribution)
        suffix = f" (top {band}%)" if band else ""
        reasons.append(f"complexity {complexity:.0f}{suffix}")
    if churn > 0:
        times = int(round(churn))
        reasons.append(
            f"changed {times} time{'s' if times != 1 else ''} in {churn_window_days} days"
        )
    if fan_in > 0:
        dependents = int(round(fan_in))
        reasons.append(f"{dependents} dependent{'s' if dependents != 1 else ''}")
    defect_reason = _defect_reason(defects)
    if defect_reason:
        reasons.append(defect_reason)
    if loc >= 400:
        reasons.append(f"{int(round(loc))} lines of code")
    if maintainability is not None and maintainability < 65:
        reasons.append(f"maintainability index {maintainability:.0f}")
    return reasons


def rank_hotspots(
    files_metrics: Mapping[str, Any],
    churn: Mapping[str, Any] | None = None,
    coupling: Mapping[str, Any] | None = None,
    defects: Mapping[str, Any] | None = None,
    *,
    top: int = 50,
    weights: Mapping[str, float] = DEFAULT_HOTSPOT_WEIGHTS,
    churn_window_days: int = 90,
) -> list[HotspotScore]:
    """Rank the repository's files by hotspot risk.

    All four inputs are keyed by repository-relative path; a ``"file::path"`` graph id is
    accepted and normalised. Values may be plain numbers, mappings or objects — a
    ``FileMetrics`` row, a :class:`~codelens_analyzer.metrics.coupling.CouplingMetrics`,
    a ``{"churn_90d": 31}`` dict and a bare ``31`` are all understood.

    Args:
        files_metrics: ``path -> complexity`` (and optionally ``loc`` /
            ``maintainability_index``, used only for the reasons).
        churn: ``path -> commits in the window``.
        coupling: ``path -> fan-in`` (or a ``CouplingMetrics``).
        defects: ``path -> defect count`` or predicted probability.
        top: Maximum number of results returned. The ``rank`` field is assigned before
            truncation, so ranks are stable regardless of ``top``.
        weights: Component weights, see :func:`hotspot_score`.
        churn_window_days: Window used to phrase the churn reason.

    Returns:
        :class:`HotspotScore` objects sorted by descending score, then descending
        complexity, then path.
    """
    metrics_by_path = _rekey(files_metrics)
    churn_by_path = _rekey(churn)
    coupling_by_path = _rekey(coupling)
    defects_by_path = _rekey(defects)

    paths = set(metrics_by_path) | set(churn_by_path) | set(coupling_by_path)
    paths |= set(defects_by_path)
    paths.discard("")
    if not paths:
        return []

    complexity_values: dict[str, float] = {}
    churn_values: dict[str, float] = {}
    fan_in_values: dict[str, float] = {}
    defect_values: dict[str, float] = {}
    for path in paths:
        complexity_values[path] = _numeric(metrics_by_path.get(path), _COMPLEXITY_KEYS)
        churn_values[path] = _numeric(churn_by_path.get(path), _CHURN_KEYS)
        fan_in_values[path] = _numeric(coupling_by_path.get(path), _FAN_IN_KEYS)
        defect_values[path] = _numeric(defects_by_path.get(path), _DEFECT_KEYS)

    max_complexity = max(complexity_values.values(), default=0.0)
    max_churn = max(churn_values.values(), default=0.0)
    max_fan_in = max(fan_in_values.values(), default=0.0)
    max_defects = max(defect_values.values(), default=0.0)
    distribution = sorted(complexity_values.values(), reverse=True)

    scores: list[HotspotScore] = []
    for path in sorted(paths):
        complexity = complexity_values[path]
        components = _components(
            complexity=complexity,
            churn=churn_values[path],
            fan_in=fan_in_values[path],
            defects=defect_values[path],
            max_complexity=max_complexity,
            max_churn=max_churn,
            max_fan_in=max_fan_in,
            max_defects=max_defects,
        )
        entry = metrics_by_path.get(path)
        maintainability: float | None = None
        if entry is not None and not isinstance(entry, int | float):
            candidate = _numeric(entry, _MI_KEYS)
            maintainability = candidate if candidate > 0 else None
        scores.append(
            HotspotScore(
                path=path,
                score=_combine(components, weights or DEFAULT_HOTSPOT_WEIGHTS),
                complexity_component=round(components[0], 4),
                churn_component=round(components[1], 4),
                centrality_component=round(components[2], 4),
                defect_component=round(components[3], 4),
                reasons=_build_reasons(
                    complexity=complexity,
                    churn=churn_values[path],
                    fan_in=fan_in_values[path],
                    defects=defect_values[path],
                    loc=_numeric(entry, _LOC_KEYS) if entry is not None else 0.0,
                    maintainability=maintainability,
                    complexity_distribution=distribution,
                    churn_window_days=int(churn_window_days),
                ),
            )
        )

    scores.sort(key=lambda item: (-item.score, -complexity_values[item.path], item.path))
    for position, entry_score in enumerate(scores, start=1):
        entry_score.rank = position
    limit = max(0, int(top))
    logger.debug("ranked %d files, returning top %d", len(scores), min(limit, len(scores)))
    return scores[:limit]


# ---------------------------------------------------------------------------
# Scatter data for the dashboard
# ---------------------------------------------------------------------------


def _median(values: Iterable[float]) -> float:
    """Return the median of ``values`` (``0.0`` for an empty sequence)."""
    ordered = sorted(values)
    if not ordered:
        return 0.0
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return float(ordered[middle])
    return (float(ordered[middle - 1]) + float(ordered[middle])) / 2.0


def _quadrant(churn: float, complexity: float, churn_axis: float, complexity_axis: float) -> str:
    """Name the (churn, complexity) quadrant a file falls into."""
    busy = churn > churn_axis
    hard = complexity > complexity_axis
    if busy and hard:
        return "hotspot"
    if hard:
        return "complex"
    if busy:
        return "churning"
    return "healthy"


def hotspot_matrix(
    files_metrics: Mapping[str, Any],
    churn: Mapping[str, Any] | None = None,
    coupling: Mapping[str, Any] | None = None,
    defects: Mapping[str, Any] | None = None,
    *,
    top: int = 200,
    weights: Mapping[str, float] = DEFAULT_HOTSPOT_WEIGHTS,
    churn_window_days: int = 90,
) -> dict[str, Any]:
    """Build the (churn x complexity) scatter plotted on the repository health page.

    The chart's value comes from the two medians drawn as cross-hairs: they split the
    files into four quadrants, and only the top-right one — changed often *and* hard to
    change — is a genuine hotspot.

    Args:
        files_metrics: ``path -> complexity`` (see :func:`rank_hotspots`).
        churn: ``path -> commits in the window``.
        coupling: ``path -> fan-in``.
        defects: ``path -> defect count`` or probability.
        top: Maximum number of points returned, highest score first.
        weights: Component weights, see :func:`hotspot_score`.
        churn_window_days: Window used for the axis label and the reasons.

    Returns:
        A JSON-serialisable dict with ``points`` (one entry per file: ``path``, ``churn``,
        ``complexity``, ``loc``, ``fan_in``, ``defects``, ``score``, ``rank``,
        ``quadrant``), the ``median_churn`` / ``median_complexity`` cross-hairs, the axis
        maxima, ``quadrant_counts`` over *all* files, ``churn_window_days``,
        ``total_files`` and whether the point list was ``truncated``.
    """
    ranked = rank_hotspots(
        files_metrics,
        churn,
        coupling,
        defects,
        top=_UNLIMITED,
        weights=weights,
        churn_window_days=churn_window_days,
    )
    metrics_by_path = _rekey(files_metrics)
    churn_by_path = _rekey(churn)
    coupling_by_path = _rekey(coupling)
    defects_by_path = _rekey(defects)

    complexity_by_path = {
        entry.path: _numeric(metrics_by_path.get(entry.path), _COMPLEXITY_KEYS) for entry in ranked
    }
    churn_counts = {
        entry.path: _numeric(churn_by_path.get(entry.path), _CHURN_KEYS) for entry in ranked
    }
    median_churn = _median(churn_counts.values())
    median_complexity = _median(complexity_by_path.values())

    quadrant_counts = {"hotspot": 0, "complex": 0, "churning": 0, "healthy": 0}
    points: list[dict[str, Any]] = []
    for entry in ranked:
        file_churn = churn_counts[entry.path]
        file_complexity = complexity_by_path[entry.path]
        quadrant = _quadrant(file_churn, file_complexity, median_churn, median_complexity)
        quadrant_counts[quadrant] += 1
        raw_metrics = metrics_by_path.get(entry.path)
        points.append(
            {
                "path": entry.path,
                "churn": round(file_churn, 2),
                "complexity": round(file_complexity, 2),
                "loc": int(_numeric(raw_metrics, _LOC_KEYS)) if raw_metrics is not None else 0,
                "fan_in": int(_numeric(coupling_by_path.get(entry.path), _FAN_IN_KEYS)),
                "defects": round(_numeric(defects_by_path.get(entry.path), _DEFECT_KEYS), 4),
                "score": entry.score,
                "rank": entry.rank,
                "quadrant": quadrant,
            }
        )

    limit = max(0, int(top))
    return {
        "points": points[:limit],
        "median_churn": round(median_churn, 2),
        "median_complexity": round(median_complexity, 2),
        "max_churn": round(max(churn_counts.values(), default=0.0), 2),
        "max_complexity": round(max(complexity_by_path.values(), default=0.0), 2),
        "quadrant_counts": quadrant_counts,
        "churn_window_days": int(churn_window_days),
        "total_files": len(ranked),
        "truncated": len(points) > limit,
    }
