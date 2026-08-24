"""Feature engineering for the CodeLens AI defect-prediction model.

This module owns the *contract* between training and inference: :data:`FEATURE_NAMES`
fixes the feature order, and every other entry point in :mod:`codelens_ml` builds its
matrices through :func:`build_feature_frame` / :func:`ensure_feature_frame` so that a
model trained today scores identically tomorrow.

The module has **no dependency on the CodeLens backend**. The bridge used by
``app.services.ml.predictor`` is :func:`features_from_signals`, which accepts a plain
``dict`` shaped like ``app.services.analysis.signals.AnalysisSignals`` and never imports
``app.*``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd

__all__ = [
    "FEATURE_DEFAULTS",
    "FEATURE_NAMES",
    "LABEL_COLUMN",
    "build_feature_frame",
    "change_entropy",
    "coerce_features",
    "ensure_feature_frame",
    "feature_vector",
    "features_from_signals",
    "shannon_entropy",
]


#: Ordered feature vector. **Normative** — build-contract section 11. Never reorder,
#: never insert in the middle; append only, and bump the model version when you do.
FEATURE_NAMES: list[str] = [
    "lines_added",
    "lines_removed",
    "files_changed",
    "symbols_changed",
    "max_complexity",
    "avg_complexity",
    "fan_in",
    "fan_out",
    "dependency_count",
    "churn_30d",
    "churn_90d",
    "author_count",
    "test_ratio",
    "blast_radius",
    "is_weekend",
    "hour_of_day",
    "entropy",
]

#: Name of the supervised target produced by :mod:`codelens_ml.dataset`.
LABEL_COLUMN = "bug_introduced"

#: Safe default for every feature. Used whenever a record omits a key or supplies a
#: value that cannot be coerced to a finite float. ``author_count`` defaults to ``1``
#: because a change always has at least one author; everything else defaults to ``0``.
FEATURE_DEFAULTS: dict[str, float] = dict.fromkeys(FEATURE_NAMES, 0.0)
FEATURE_DEFAULTS["author_count"] = 1.0


# Keys that may carry a per-file change distribution used to compute ``entropy``.
# Values may be plain numbers, or mappings such as ``{"additions": 3, "deletions": 1}``.
_DISTRIBUTION_KEYS: tuple[str, ...] = (
    "per_file_changes",
    "file_changes",
    "changed_file_stats",
    "changes_per_file",
    "file_change_counts",
)

# Keys that may carry the timestamp used for ``is_weekend`` / ``hour_of_day``.
_TIMESTAMP_KEYS: tuple[str, ...] = (
    "committed_at",
    "authored_at",
    "commit_time",
    "opened_at",
    "created_at",
    "timestamp",
)

# Per-feature lookup chain used by :func:`features_from_signals`. The first key present
# in the signals mapping wins. Features requiring arithmetic are handled separately.
_SIGNAL_SOURCES: dict[str, tuple[str, ...]] = {
    "lines_added": ("lines_added", "additions"),
    "lines_removed": ("lines_removed", "deletions"),
    "files_changed": ("files_changed", "changed_files"),
    "symbols_changed": ("symbols_changed",),
    "max_complexity": ("max_complexity",),
    "avg_complexity": ("avg_complexity",),
    "fan_in": ("fan_in", "max_fan_in", "direct_dependents"),
    "churn_30d": ("churn_30d", "churn_score"),
    "churn_90d": ("churn_90d", "churn_score"),
    "author_count": ("author_count",),
    "test_ratio": ("test_ratio", "test_coverage_ratio"),
    "blast_radius": ("blast_radius",),
}


# --------------------------------------------------------------------------------------
# Coercion helpers
# --------------------------------------------------------------------------------------


def _coerce_float(value: Any, default: float = 0.0) -> float:
    """Coerce ``value`` to a finite ``float``, returning ``default`` when impossible."""
    if value is None:
        return default
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else default
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            number = float(text)
        except ValueError:
            return default
        return number if math.isfinite(number) else default
    if isinstance(value, Mapping):
        return float(len(value))
    if isinstance(value, (list, tuple, set, frozenset)):
        return float(len(value))
    try:
        number = float(value)  # numpy scalars, Decimal, ...
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _optional_float(value: Any) -> float | None:
    """Return ``value`` as a finite float, or ``None`` when it is absent/unusable."""
    result = _coerce_float(value, default=float("nan"))
    return None if math.isnan(result) else result


def _first_present(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any | None:
    """Return the value of the first key of ``keys`` present in ``mapping``."""
    for key in keys:
        if key in mapping:
            value = mapping[key]
            if value is not None:
                return value
    return None


def _as_counts(value: Any) -> list[float]:
    """Normalise a per-file change distribution into a list of non-negative weights."""
    items: Iterable[Any]
    if isinstance(value, Mapping):
        items = value.values()
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = value
    else:
        return []

    counts: list[float] = []
    for item in items:
        if isinstance(item, Mapping):
            total = _coerce_float(item.get("additions")) + _coerce_float(item.get("deletions"))
            if total == 0.0:
                total = _coerce_float(item.get("changes")) or _coerce_float(item.get("count"))
        else:
            total = _coerce_float(item)
        if total > 0:
            counts.append(total)
    return counts


def _coerce_datetime(value: Any) -> datetime | None:
    """Best-effort conversion of ``value`` to an aware ``datetime`` (UTC when naive)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


# --------------------------------------------------------------------------------------
# Entropy
# --------------------------------------------------------------------------------------


def shannon_entropy(counts: Iterable[float]) -> float:
    """Return the Shannon entropy (in bits) of a distribution given as raw counts.

    ``H = -sum(p_i * log2(p_i))`` over the normalised, strictly positive counts. A change
    concentrated in a single file scores ``0.0``; a change spread evenly across ``n``
    files scores ``log2(n)``. Empty or degenerate input returns ``0.0``.
    """
    weights = [float(count) for count in counts if _coerce_float(count) > 0]
    total = math.fsum(weights)
    if total <= 0 or len(weights) < 2:
        return 0.0
    entropy = 0.0
    for weight in weights:
        probability = weight / total
        if probability > 0:
            entropy -= probability * math.log2(probability)
    return max(entropy, 0.0)


def change_entropy(distribution: Mapping[str, Any] | Sequence[Any]) -> float:
    """Shannon entropy of a per-file change distribution.

    ``distribution`` may be a mapping of ``path -> changed_lines``, a mapping of
    ``path -> {"additions": int, "deletions": int}``, or a plain sequence of counts.
    """
    return shannon_entropy(_as_counts(distribution))


def _resolve_entropy(record: Mapping[str, Any], files_changed: float) -> float:
    """Resolve the ``entropy`` feature for a single record.

    Precedence: an explicit ``entropy`` value, then a per-file change distribution, then
    the maximum-entropy assumption ``log2(files_changed)`` (a uniform spread across the
    changed files). The last branch is a documented approximation used when the caller
    only knows *how many* files changed, not *how much* each one changed.
    """
    explicit = _optional_float(record.get("entropy"))
    if explicit is not None:
        return max(explicit, 0.0)
    for key in _DISTRIBUTION_KEYS:
        if key in record:
            counts = _as_counts(record[key])
            if counts:
                return shannon_entropy(counts)
    if files_changed >= 2:
        return math.log2(files_changed)
    return 0.0


# --------------------------------------------------------------------------------------
# Record -> feature mapping
# --------------------------------------------------------------------------------------


def coerce_features(record: Mapping[str, Any]) -> dict[str, float]:
    """Project an arbitrary mapping onto :data:`FEATURE_NAMES` as finite floats.

    Missing keys fall back to :data:`FEATURE_DEFAULTS`; unusable values (``None``,
    non-numeric strings, ``NaN``, ``inf``) are replaced by the same defaults. ``entropy``
    is derived through :func:`_resolve_entropy` when it is not supplied directly.
    """
    values: dict[str, float] = {}
    for name in FEATURE_NAMES:
        if name == "entropy":
            continue
        default = FEATURE_DEFAULTS[name]
        values[name] = _coerce_float(record.get(name, default), default=default)

    values["files_changed"] = max(values["files_changed"], 0.0)
    values["entropy"] = _resolve_entropy(record, values["files_changed"])
    values["is_weekend"] = 1.0 if values["is_weekend"] >= 0.5 else 0.0
    values["hour_of_day"] = float(min(max(values["hour_of_day"], 0.0), 23.0))
    values["test_ratio"] = float(min(max(values["test_ratio"], 0.0), 1.0))
    return {name: values[name] for name in FEATURE_NAMES}


def feature_vector(features: Mapping[str, Any]) -> list[float]:
    """Return the ordered numeric vector for ``features`` (same order as FEATURE_NAMES)."""
    coerced = coerce_features(features)
    return [coerced[name] for name in FEATURE_NAMES]


def build_feature_frame(records: Iterable[Mapping[str, Any]]) -> pd.DataFrame:
    """Build a ``DataFrame`` with exactly :data:`FEATURE_NAMES` columns, in order.

    Every record is coerced through :func:`coerce_features`, so partial dictionaries,
    ``None`` values and stray non-numeric entries are all tolerated. The returned frame
    is always ``float64`` and free of ``NaN``/``inf``, which is what both XGBoost and the
    scikit-learn calibrator expect.
    """
    rows = [coerce_features(record) for record in records]
    if not rows:
        empty = pd.DataFrame({name: pd.Series(dtype="float64") for name in FEATURE_NAMES})
        return empty[FEATURE_NAMES]
    frame = pd.DataFrame(rows, columns=FEATURE_NAMES)
    return frame.astype("float64")


def ensure_feature_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of ``frame`` restricted and reordered to :data:`FEATURE_NAMES`.

    Missing columns are created from :data:`FEATURE_DEFAULTS`, non-numeric cells are
    coerced, and ``NaN``/``inf`` are replaced by defaults. Unlike
    :func:`build_feature_frame` this is a vectorised path used for large training frames
    that already carry the feature columns.
    """
    columns: dict[str, pd.Series] = {}
    for name in FEATURE_NAMES:
        default = FEATURE_DEFAULTS[name]
        if name in frame.columns:
            series = pd.to_numeric(frame[name], errors="coerce")
            series = series.replace([np.inf, -np.inf], np.nan).fillna(default)
        else:
            series = pd.Series(default, index=frame.index, dtype="float64")
        columns[name] = series.astype("float64")
    result = pd.DataFrame(columns, index=frame.index)
    result["is_weekend"] = (result["is_weekend"] >= 0.5).astype("float64")
    result["hour_of_day"] = result["hour_of_day"].clip(lower=0.0, upper=23.0)
    result["test_ratio"] = result["test_ratio"].clip(lower=0.0, upper=1.0)
    return result[FEATURE_NAMES]


# --------------------------------------------------------------------------------------
# Backend bridge
# --------------------------------------------------------------------------------------


def features_from_signals(
    signals: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, float]:
    """Map an ``AnalysisSignals``-shaped dictionary onto :data:`FEATURE_NAMES`.

    This is the bridge the backend risk engine uses. It deliberately accepts a plain
    ``dict`` (``dataclasses.asdict(signals)`` or ``pr_analysis.signals`` straight out of
    JSONB) so that ``codelens_ml`` never imports ``app.*``.

    Direct mappings::

        lines_added      <- lines_added
        lines_removed    <- lines_removed
        files_changed    <- files_changed
        symbols_changed  <- symbols_changed
        max_complexity   <- max_complexity
        avg_complexity   <- avg_complexity
        blast_radius     <- blast_radius
        test_ratio       <- test_coverage_ratio
        author_count     <- author_count (default 1.0)

    Documented approximations — ``AnalysisSignals`` is a PR-level view of the dependency
    graph and carries no raw graph degrees, so:

    * ``fan_in`` uses ``max_fan_in`` (falling back to ``direct_dependents``): the highest
      incoming-edge count among the changed symbols.
    * ``fan_out`` uses ``symbols_affected - symbols_changed``: the impacted-but-unchanged
      symbols, i.e. the outward reach of the change.
    * ``dependency_count`` uses ``direct_dependents + indirect_dependents``: the size of
      the traversed dependency neighbourhood.
    * ``churn_30d`` / ``churn_90d`` both fall back to the single aggregate ``churn_score``
      when the windowed counters are absent.
    * ``entropy`` is computed from a per-file change distribution when the signals carry
      one (``per_file_changes`` and friends); otherwise it falls back to the
      maximum-entropy assumption ``log2(files_changed)``.

    ``now`` (keyword-only, for deterministic tests) overrides the timestamp used for
    ``is_weekend`` / ``hour_of_day`` when the signals carry no commit/PR timestamp.
    """
    record: dict[str, Any] = {}

    for name, keys in _SIGNAL_SOURCES.items():
        value = _first_present(signals, keys)
        if value is not None:
            record[name] = value

    if "fan_out" in signals:
        record["fan_out"] = signals["fan_out"]
    else:
        symbols_affected = _coerce_float(signals.get("symbols_affected"))
        symbols_changed = _coerce_float(signals.get("symbols_changed"))
        record["fan_out"] = max(symbols_affected - symbols_changed, 0.0)

    if "dependency_count" in signals:
        record["dependency_count"] = signals["dependency_count"]
    else:
        record["dependency_count"] = _coerce_float(
            signals.get("direct_dependents")
        ) + _coerce_float(signals.get("indirect_dependents"))

    if "author_count" not in signals:
        record["author_count"] = FEATURE_DEFAULTS["author_count"]

    timestamp = _coerce_datetime(_first_present(signals, _TIMESTAMP_KEYS))
    if timestamp is None:
        timestamp = now if now is not None else datetime.now(tz=UTC)
    if "is_weekend" in signals:
        record["is_weekend"] = signals["is_weekend"]
    else:
        record["is_weekend"] = 1.0 if timestamp.weekday() >= 5 else 0.0
    if "hour_of_day" in signals:
        record["hour_of_day"] = signals["hour_of_day"]
    else:
        record["hour_of_day"] = float(timestamp.hour)

    if "entropy" in signals:
        record["entropy"] = signals["entropy"]
    else:
        for key in _DISTRIBUTION_KEYS:
            if key in signals:
                record[key] = signals[key]
                break

    return coerce_features(record)
