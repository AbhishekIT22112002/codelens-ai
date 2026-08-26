"""Evaluation metrics for the CodeLens defect predictor.

Defect prediction is a heavily imbalanced, *ranking-and-calibration* problem: a model
that is 97 % accurate by predicting "no bug" everywhere is useless, and an uncalibrated
score cannot be blended into the deterministic risk breakdown. So the report covers

* discrimination — ROC-AUC and PR-AUC (average precision),
* calibration — Brier score, log loss and a 10-bin reliability table,
* operating point — precision / recall / F1 / confusion matrix at a chosen threshold,
* explainability — the top-20 features by XGBoost *gain*.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import (
    accuracy_score,
    average_precision_score,
    brier_score_loss,
    confusion_matrix,
    log_loss,
    precision_recall_fscore_support,
    roc_auc_score,
)

from codelens_ml.features import FEATURE_NAMES, LABEL_COLUMN, ensure_feature_frame

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_THRESHOLD",
    "best_threshold",
    "calibration_table",
    "evaluate",
    "find_booster",
    "format_report",
    "gain_importances",
    "predict_proba",
]

DEFAULT_THRESHOLD = 0.5
_TOP_FEATURES = 20


def _sigmoid(values: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(values, -50.0, 50.0)))


def predict_proba(model: Any, features: pd.DataFrame) -> np.ndarray:
    """Return positive-class probabilities for ``features`` from any estimator shape."""
    if hasattr(model, "predict_proba"):
        proba = np.asarray(model.predict_proba(features), dtype=float)
        if proba.ndim == 2 and proba.shape[1] >= 2:
            return np.clip(proba[:, 1], 0.0, 1.0)
        return np.clip(proba.ravel(), 0.0, 1.0)
    if hasattr(model, "decision_function"):
        scores = np.asarray(model.decision_function(features), dtype=float)
        return np.clip(_sigmoid(scores.ravel()), 0.0, 1.0)
    return np.clip(np.asarray(model.predict(features), dtype=float).ravel(), 0.0, 1.0)


def _unwrap_estimators(model: Any) -> list[Any]:
    """Return ``model`` and any estimators nested inside calibration wrappers."""
    seen: set[int] = set()
    found: list[Any] = []
    queue: list[tuple[Any, int]] = [(model, 0)]

    while queue:
        candidate, depth = queue.pop(0)
        if candidate is None or depth > 4 or id(candidate) in seen:
            continue
        seen.add(id(candidate))
        found.append(candidate)
        for attribute in ("base_model", "estimator", "base_estimator", "estimator_"):
            nested = getattr(candidate, attribute, None)
            if nested is not None and not isinstance(nested, (str, bytes)):
                queue.append((nested, depth + 1))
        for wrapper in getattr(candidate, "calibrated_classifiers_", None) or ():
            queue.append((wrapper, depth + 1))

    return found


def find_booster(model: Any, base_model: Any | None = None) -> Any | None:
    """Locate the underlying XGBoost ``Booster`` behind an estimator, if any."""
    for candidate in (base_model, model):
        if candidate is None:
            continue
        for estimator in _unwrap_estimators(candidate):
            getter = getattr(estimator, "get_booster", None)
            if callable(getter):
                try:
                    return getter()
                except Exception:  # noqa: BLE001 - probing a third-party estimator:
                    # any failure just means this is not an XGBoost model, so fall through
                    # to the next candidate.
                    logger.debug("get_booster() failed on %r", type(estimator), exc_info=True)
            if hasattr(estimator, "get_score") and hasattr(estimator, "predict"):
                return estimator
    return None


def gain_importances(
    model: Any,
    feature_names: Sequence[str] | None = None,
    *,
    base_model: Any | None = None,
    top_n: int = _TOP_FEATURES,
) -> list[tuple[str, float]]:
    """Return the ``top_n`` ``(feature, gain)`` pairs, sorted by descending gain.

    Falls back to ``feature_importances_`` (normalised) when no XGBoost booster can be
    reached, and to an empty list when the model exposes neither.
    """
    names = list(feature_names) if feature_names else list(FEATURE_NAMES)
    booster = find_booster(model, base_model)
    scores: dict[str, float] = {}

    if booster is not None:
        try:
            raw = booster.get_score(importance_type="gain")
        except Exception:  # noqa: BLE001 - third-party booster call; on any failure
            # fall back to `feature_importances_` below rather than losing the report.
            logger.debug("booster.get_score failed", exc_info=True)
            raw = {}
        for key, value in raw.items():
            if key in names:
                scores[key] = float(value)
            elif key.startswith("f") and key[1:].isdigit():
                index = int(key[1:])
                if 0 <= index < len(names):
                    scores[names[index]] = float(value)

    if not scores:
        for estimator in [*_unwrap_estimators(base_model), *_unwrap_estimators(model)]:
            values = getattr(estimator, "feature_importances_", None)
            if values is None:
                continue
            array = np.asarray(values, dtype=float).ravel()
            if array.size == 0:
                continue
            # Normalise to weights summing to 1 so these are comparable with the gain
            # scores above. Bound to a new name rather than reassigning `array`: dividing
            # widens the shape parameter that `.ravel()` narrowed, so mypy rejects the
            # reassignment even though the value is fine.
            total = float(array.sum())
            weights = array / total if total > 0 else array
            scores = {
                names[index]: float(weights[index])
                for index in range(min(len(names), weights.size))
            }
            break

    ordered = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    return [(name, round(value, 6)) for name, value in ordered[:top_n]]


def calibration_table(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    *,
    n_bins: int = 10,
) -> list[dict[str, float | int]]:
    """Return a reliability table with ``n_bins`` equal-width probability bins."""
    edges = np.linspace(0.0, 1.0, int(n_bins) + 1)
    indices = np.clip(np.digitize(y_prob, edges[1:-1], right=False), 0, int(n_bins) - 1)
    rows: list[dict[str, float | int]] = []
    for bin_index in range(int(n_bins)):
        mask = indices == bin_index
        count = int(mask.sum())
        rows.append(
            {
                "bin": bin_index,
                "lower": float(edges[bin_index]),
                "upper": float(edges[bin_index + 1]),
                "count": count,
                "mean_predicted": float(y_prob[mask].mean()) if count else 0.0,
                "fraction_positive": float(y_true[mask].mean()) if count else 0.0,
            }
        )
    return rows


def best_threshold(y_true: np.ndarray, y_prob: np.ndarray) -> tuple[float, float]:
    """Return the ``(threshold, f1)`` maximising F1 over a 1 %-step sweep."""
    if y_true.size == 0 or len(np.unique(y_true)) < 2:
        return DEFAULT_THRESHOLD, 0.0
    best_value = DEFAULT_THRESHOLD
    best_score = -1.0
    for threshold in np.round(np.arange(0.05, 0.96, 0.01), 2):
        predicted = (y_prob >= threshold).astype(int)
        _, _, f1, _ = precision_recall_fscore_support(
            y_true, predicted, average="binary", zero_division=0
        )
        if float(f1) > best_score:
            best_score = float(f1)
            best_value = float(threshold)
    return best_value, max(best_score, 0.0)


def evaluate(
    model: Any,
    df: pd.DataFrame,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    n_bins: int = 10,
    label_column: str = LABEL_COLUMN,
    feature_names: Sequence[str] | None = None,
    base_model: Any | None = None,
) -> dict[str, Any]:
    """Score ``model`` on ``df`` and return a JSON-serialisable metrics dictionary.

    ``df`` must carry the :data:`~codelens_ml.features.FEATURE_NAMES` columns plus the
    label column. Missing feature columns are filled with their documented defaults by
    :func:`~codelens_ml.features.ensure_feature_frame`.

    Metrics that are undefined for the given data (for example ROC-AUC on a single-class
    test fold) are reported as ``None`` rather than raising.
    """
    if label_column not in df.columns:
        raise ValueError(f"dataframe has no label column {label_column!r}")

    frame = df.reset_index(drop=True)
    labels = pd.to_numeric(frame[label_column], errors="coerce")
    valid = labels.notna().to_numpy()
    frame = frame.loc[valid].reset_index(drop=True)
    y_true = labels.loc[valid].to_numpy(dtype=int)

    features = ensure_feature_frame(frame)
    y_prob = predict_proba(model, features) if len(frame) else np.empty(0, dtype=float)

    report: dict[str, Any] = {
        "n_samples": len(frame),
        "n_positive": int(y_true.sum()) if y_true.size else 0,
        "positive_rate": float(y_true.mean()) if y_true.size else 0.0,
        "threshold": float(threshold),
        "roc_auc": None,
        "pr_auc": None,
        "brier": None,
        "log_loss": None,
        "precision": 0.0,
        "recall": 0.0,
        "f1": 0.0,
        "accuracy": 0.0,
        "confusion_matrix": {"tn": 0, "fp": 0, "fn": 0, "tp": 0},
        "calibration": [],
        "feature_importances": gain_importances(
            model, feature_names, base_model=base_model, top_n=_TOP_FEATURES
        ),
        "best_threshold": float(threshold),
        "best_threshold_f1": 0.0,
    }
    if not len(frame):
        return report

    both_classes = len(np.unique(y_true)) > 1
    if both_classes:
        report["roc_auc"] = float(roc_auc_score(y_true, y_prob))
        report["pr_auc"] = float(average_precision_score(y_true, y_prob))
        report["log_loss"] = float(log_loss(y_true, y_prob, labels=[0, 1]))
    report["brier"] = float(brier_score_loss(y_true, y_prob))

    predicted = (y_prob >= float(threshold)).astype(int)
    precision, recall, f1, _ = precision_recall_fscore_support(
        y_true, predicted, average="binary", zero_division=0
    )
    report["precision"] = float(precision)
    report["recall"] = float(recall)
    report["f1"] = float(f1)
    report["accuracy"] = float(accuracy_score(y_true, predicted))

    matrix = confusion_matrix(y_true, predicted, labels=[0, 1])
    report["confusion_matrix"] = {
        "tn": int(matrix[0][0]),
        "fp": int(matrix[0][1]),
        "fn": int(matrix[1][0]),
        "tp": int(matrix[1][1]),
    }
    report["calibration"] = calibration_table(y_true, y_prob, n_bins=n_bins)
    chosen, chosen_f1 = best_threshold(y_true, y_prob)
    report["best_threshold"] = chosen
    report["best_threshold_f1"] = chosen_f1
    return report


def _fmt(value: Any, spec: str = ".4f") -> str:
    if value is None:
        return "n/a"
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    try:
        return format(float(value), spec)
    except (TypeError, ValueError):
        return str(value)


def format_report(report: dict[str, Any]) -> str:
    """Render :func:`evaluate`'s dictionary as a fixed-width text report for the CLI."""
    matrix = report.get("confusion_matrix", {})
    lines: list[str] = [
        "CodeLens defect model - evaluation",
        "=" * 62,
        f"samples            {report.get('n_samples', 0)}",
        f"positives          {report.get('n_positive', 0)} "
        f"({_fmt(report.get('positive_rate'), '.2%')})",
        "",
        "Discrimination",
        "-" * 62,
        f"ROC-AUC            {_fmt(report.get('roc_auc'))}",
        f"PR-AUC             {_fmt(report.get('pr_auc'))}",
        "",
        "Calibration",
        "-" * 62,
        f"Brier score        {_fmt(report.get('brier'))}",
        f"Log loss           {_fmt(report.get('log_loss'))}",
        "",
        f"Operating point (threshold {_fmt(report.get('threshold'), '.2f')})",
        "-" * 62,
        f"precision          {_fmt(report.get('precision'))}",
        f"recall             {_fmt(report.get('recall'))}",
        f"F1                 {_fmt(report.get('f1'))}",
        f"accuracy           {_fmt(report.get('accuracy'))}",
        f"confusion          tn={matrix.get('tn', 0)} fp={matrix.get('fp', 0)} "
        f"fn={matrix.get('fn', 0)} tp={matrix.get('tp', 0)}",
        f"best F1 threshold  {_fmt(report.get('best_threshold'), '.2f')} "
        f"(F1={_fmt(report.get('best_threshold_f1'))})",
    ]

    calibration = report.get("calibration") or []
    if calibration:
        lines += [
            "",
            "Reliability table",
            "-" * 62,
            f"{'bin':>12}  {'n':>7}  {'predicted':>10}  {'observed':>10}",
        ]
        for row in calibration:
            label = f"{row['lower']:.1f}-{row['upper']:.1f}"
            lines.append(
                f"{label:>12}  {int(row['count']):>7}  "
                f"{row['mean_predicted']:>10.4f}  {row['fraction_positive']:>10.4f}"
            )

    importances = report.get("feature_importances") or []
    if importances:
        lines += ["", f"Top {len(importances)} features by gain", "-" * 62]
        for name, value in importances:
            lines.append(f"{name:<24} {float(value):>14.6f}")

    return "\n".join(lines)
