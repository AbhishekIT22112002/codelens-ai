"""Train the CodeLens defect-prediction model.

Pipeline
--------

1. **Time-ordered split.** When the frame carries ``committed_at`` the rows are sorted by
   commit time and the *last* ``test_size`` fraction becomes the test set. A random split
   would leak the future into the past: the causal features built by
   :mod:`codelens_ml.dataset` (co-change degree, churn windows, author counts) are
   cumulative, and the SZZ-lite label of an early commit is decided by *later* fix
   commits. Random K-fold on such data produces optimistic AUCs that collapse in
   production. Only when no timestamp column exists do we fall back to a stratified
   random split, and the choice is recorded in ``metadata.json``.
2. **XGBoost** (``binary:logistic``, ``hist``) with ``scale_pos_weight = neg / pos`` to
   counter the ~5-15 % positive rate, and early stopping on a chronologically held-out
   validation slice cut from the *end* of the training portion.
3. **Probability calibration** with ``CalibratedClassifierCV`` on that validation slice —
   isotonic when there is enough data, Platt scaling otherwise. Gradient-boosted trees
   with ``scale_pos_weight`` produce badly-shifted scores, and the risk engine blends the
   output with deterministic 0..1 signals, so calibration is mandatory.
4. **Persistence** through :mod:`codelens_ml.registry` — ``out_dir/model.joblib`` and
   ``out_dir/metadata.json``.
"""

from __future__ import annotations

import logging
import platform
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import sklearn
from sklearn.calibration import CalibratedClassifierCV

from codelens_ml import registry
from codelens_ml.evaluate import DEFAULT_THRESHOLD, best_threshold, evaluate, predict_proba
from codelens_ml.features import FEATURE_NAMES, LABEL_COLUMN, ensure_feature_frame

try:  # xgboost is a hard dependency for training but not for inference.
    import xgboost as xgb

    XGBOOST_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised only on incomplete installs
    xgb = None  # type: ignore[assignment]
    XGBOOST_AVAILABLE = False

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_PARAMS",
    "MIN_TRAINING_ROWS",
    "TrainingReport",
    "train",
]

#: Minimum number of labelled rows worth training on.
MIN_TRAINING_ROWS = 40

#: Baseline hyper-parameters. Deliberately conservative: defect datasets are small and
#: noisy, so shallow trees with a low learning rate and strong subsampling generalise
#: better than an aggressively tuned model.
DEFAULT_PARAMS: dict[str, Any] = {
    "objective": "binary:logistic",
    "eval_metric": "aucpr",
    "tree_method": "hist",
    "n_estimators": 600,
    "learning_rate": 0.05,
    "max_depth": 5,
    "min_child_weight": 2.0,
    "subsample": 0.85,
    "colsample_bytree": 0.85,
    "reg_lambda": 1.5,
    "reg_alpha": 0.0,
    "gamma": 0.0,
    "max_delta_step": 1,
}

_EARLY_STOPPING_ROUNDS = 50
_VALIDATION_FRACTION = 0.15
_MIN_VALIDATION_ROWS = 20
_MIN_CALIBRATION_ROWS = 30
_ISOTONIC_MIN_ROWS = 200
_ISOTONIC_MIN_POSITIVES = 25


@dataclass(slots=True)
class TrainingReport:
    """Everything a human (or the CLI) needs to judge a training run."""

    version: str
    trained_at: str
    model_path: str
    metadata_path: str
    n_samples: int
    n_train: int
    n_valid: int
    n_test: int
    n_features: int
    positive_rate: float
    scale_pos_weight: float
    split_strategy: str
    calibration: str
    threshold: float
    best_iteration: int | None
    metrics: dict[str, Any] = field(default_factory=dict)
    validation_metrics: dict[str, Any] = field(default_factory=dict)
    feature_importances: list[tuple[str, float]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable view of the report."""
        data = asdict(self)
        data["feature_importances"] = [
            [name, float(value)] for name, value in self.feature_importances
        ]
        return data

    def summary(self) -> str:
        """Return a short human-readable one-screen summary."""
        roc = self.metrics.get("roc_auc")
        pr_auc = self.metrics.get("pr_auc")
        brier = self.metrics.get("brier")
        lines = [
            f"model version      {self.version}",
            f"trained at         {self.trained_at}",
            f"artefact           {self.model_path}",
            f"rows               {self.n_samples} "
            f"(train={self.n_train} valid={self.n_valid} test={self.n_test})",
            f"positive rate      {self.positive_rate:.4f}",
            f"scale_pos_weight   {self.scale_pos_weight:.3f}",
            f"split              {self.split_strategy}",
            f"calibration        {self.calibration}",
            f"threshold          {self.threshold:.2f}",
            f"best_iteration     {self.best_iteration if self.best_iteration is not None else '-'}",
            f"test ROC-AUC       {roc if roc is None else f'{roc:.4f}'}",
            f"test PR-AUC        {pr_auc if pr_auc is None else f'{pr_auc:.4f}'}",
            f"test Brier         {brier if brier is None else f'{brier:.4f}'}",
        ]
        if self.warnings:
            lines.append("warnings           " + "; ".join(self.warnings))
        return "\n".join(lines)


def _prepare(df: pd.DataFrame, label_column: str) -> pd.DataFrame:
    if label_column not in df.columns:
        raise ValueError(
            f"training frame has no {label_column!r} column; "
            f"build one with codelens_ml.dataset.build_dataset_from_git"
        )
    frame = df.reset_index(drop=True).copy()
    labels = pd.to_numeric(frame[label_column], errors="coerce")
    frame = frame.loc[labels.notna()].reset_index(drop=True)
    frame[label_column] = labels.loc[labels.notna()].astype(int).to_numpy()
    if len(frame) < MIN_TRAINING_ROWS:
        raise ValueError(
            f"need at least {MIN_TRAINING_ROWS} labelled rows to train, got {len(frame)}"
        )
    if frame[label_column].nunique() < 2:
        raise ValueError("training frame contains a single class; cannot fit a classifier")
    return frame


def _split(
    frame: pd.DataFrame,
    *,
    label_column: str,
    test_size: float,
    random_state: int,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, str]:
    """Return ``(train, valid, test, strategy)`` — time-ordered whenever possible."""
    if "committed_at" in frame.columns:
        timestamps = pd.to_datetime(frame["committed_at"], utc=True, errors="coerce")
        if timestamps.notna().all():
            ordered = frame.assign(_ts=timestamps).sort_values(
                ["_ts", label_column], kind="mergesort"
            )
            ordered = ordered.drop(columns=["_ts"]).reset_index(drop=True)
            strategy = "time_ordered"
        else:
            ordered = frame
            strategy = "random_stratified"
    else:
        ordered = frame
        strategy = "random_stratified"

    total = len(ordered)
    n_test = max(round(total * float(test_size)), 1)
    n_test = min(n_test, total - MIN_TRAINING_ROWS // 2)

    if strategy == "time_ordered":
        train_pool = ordered.iloc[: total - n_test].reset_index(drop=True)
        test = ordered.iloc[total - n_test :].reset_index(drop=True)
    else:
        from sklearn.model_selection import train_test_split

        stratify = ordered[label_column] if ordered[label_column].nunique() > 1 else None
        train_pool, test = train_test_split(
            ordered,
            test_size=n_test,
            random_state=random_state,
            stratify=stratify,
            shuffle=True,
        )
        train_pool = train_pool.reset_index(drop=True)
        test = test.reset_index(drop=True)

    n_valid = round(len(train_pool) * _VALIDATION_FRACTION)
    if n_valid < _MIN_VALIDATION_ROWS or len(train_pool) - n_valid < MIN_TRAINING_ROWS // 2:
        empty = train_pool.iloc[0:0].reset_index(drop=True)
        return train_pool, empty, test, strategy

    if strategy == "time_ordered":
        train = train_pool.iloc[: len(train_pool) - n_valid].reset_index(drop=True)
        valid = train_pool.iloc[len(train_pool) - n_valid :].reset_index(drop=True)
    else:
        from sklearn.model_selection import train_test_split

        stratify = train_pool[label_column] if train_pool[label_column].nunique() > 1 else None
        train, valid = train_test_split(
            train_pool,
            test_size=n_valid,
            random_state=random_state,
            stratify=stratify,
            shuffle=True,
        )
        train = train.reset_index(drop=True)
        valid = valid.reset_index(drop=True)
    return train, valid, test, strategy


def _build_classifier(
    *,
    scale_pos_weight: float,
    random_state: int,
    early_stopping: bool,
    params: dict[str, Any] | None,
) -> Any:
    settings = dict(DEFAULT_PARAMS)
    if params:
        settings.update(params)
    settings["scale_pos_weight"] = float(scale_pos_weight)
    settings["random_state"] = int(random_state)
    settings["n_jobs"] = settings.get("n_jobs", 0)
    if early_stopping:
        settings["early_stopping_rounds"] = _EARLY_STOPPING_ROUNDS
    return xgb.XGBClassifier(**settings)


def _calibrate(
    model: Any,
    x_valid: pd.DataFrame,
    y_valid: np.ndarray,
) -> tuple[Any, str, list[str]]:
    """Wrap ``model`` in a probability calibrator fitted on the validation slice."""
    warnings: list[str] = []
    if len(y_valid) < _MIN_CALIBRATION_ROWS or len(np.unique(y_valid)) < 2:
        warnings.append("calibration skipped: validation slice too small or single-class")
        return model, "none", warnings

    positives = int(y_valid.sum())
    negatives = int(len(y_valid) - positives)
    method = (
        "isotonic"
        if len(y_valid) >= _ISOTONIC_MIN_ROWS and positives >= _ISOTONIC_MIN_POSITIVES
        else "sigmoid"
    )
    n_splits = max(min(5, positives, negatives), 2)

    try:
        from sklearn.frozen import FrozenEstimator

        calibrator = CalibratedClassifierCV(
            FrozenEstimator(model), method=method, cv=n_splits
        )
    except ImportError:  # pragma: no cover - scikit-learn < 1.6
        calibrator = CalibratedClassifierCV(model, method=method, cv="prefit")

    try:
        calibrator.fit(x_valid, y_valid)
    except Exception as exc:  # noqa: BLE001 - never lose a trained model to calibration
        logger.warning("calibration failed (%s); falling back to the raw model", exc)
        warnings.append(f"calibration failed: {exc}")
        return model, "none", warnings

    return calibrator, method, warnings


def train(
    df: pd.DataFrame,
    out_dir: str | Path,
    *,
    test_size: float = 0.2,
    random_state: int = 42,
    label_column: str = LABEL_COLUMN,
    params: dict[str, Any] | None = None,
    feature_names: Sequence[str] | None = None,
) -> TrainingReport:
    """Train, calibrate, evaluate and persist a defect-prediction model.

    Parameters
    ----------
    df:
        Frame carrying the :data:`~codelens_ml.features.FEATURE_NAMES` columns and a
        ``bug_introduced`` label. A ``committed_at`` column enables the time-ordered
        split (strongly recommended — see the module docstring).
    out_dir:
        Directory receiving ``model.joblib`` and ``metadata.json``; created if needed.
    test_size:
        Fraction of the rows held out as the final, never-trained-on test set.
    random_state:
        Seed for XGBoost and for the random fallback split.

    Returns
    -------
    TrainingReport
        Split sizes, calibration method, the chosen operating threshold, the test metrics
        from :func:`codelens_ml.evaluate.evaluate`, and the artefact paths.
    """
    if not XGBOOST_AVAILABLE:  # pragma: no cover - install-dependent
        raise RuntimeError(
            "xgboost is required for training; install codelens-ml with its pinned "
            "dependencies (xgboost==2.1.3)"
        )
    if not 0.0 < float(test_size) < 0.9:
        raise ValueError(f"test_size must be in (0, 0.9), got {test_size!r}")

    names = list(feature_names) if feature_names else list(FEATURE_NAMES)
    frame = _prepare(df, label_column)
    train_df, valid_df, test_df, strategy = _split(
        frame, label_column=label_column, test_size=test_size, random_state=random_state
    )

    x_train = ensure_feature_frame(train_df)
    y_train = train_df[label_column].to_numpy(dtype=int)
    x_valid = ensure_feature_frame(valid_df)
    y_valid = valid_df[label_column].to_numpy(dtype=int)

    positives = int(y_train.sum())
    negatives = int(len(y_train) - positives)
    scale_pos_weight = float(negatives) / float(max(positives, 1))

    warnings: list[str] = []
    use_early_stopping = len(y_valid) >= _MIN_VALIDATION_ROWS and len(np.unique(y_valid)) > 1
    if not use_early_stopping and len(valid_df):
        warnings.append("early stopping disabled: validation slice is single-class")
    elif not len(valid_df):
        warnings.append("early stopping disabled: no validation slice available")

    classifier = _build_classifier(
        scale_pos_weight=scale_pos_weight,
        random_state=random_state,
        early_stopping=use_early_stopping,
        params=params,
    )
    if use_early_stopping:
        classifier.fit(x_train, y_train, eval_set=[(x_valid, y_valid)], verbose=False)
    else:
        classifier.fit(x_train, y_train, verbose=False)

    best_iteration = getattr(classifier, "best_iteration", None)
    best_iteration = int(best_iteration) if best_iteration is not None else None

    calibrated, calibration_method, calibration_warnings = _calibrate(
        classifier, x_valid, y_valid
    )
    warnings.extend(calibration_warnings)

    threshold = DEFAULT_THRESHOLD
    validation_metrics: dict[str, Any] = {}
    if len(valid_df) and len(np.unique(y_valid)) > 1:
        valid_probabilities = predict_proba(calibrated, x_valid)
        threshold, _ = best_threshold(y_valid, valid_probabilities)
        validation_metrics = evaluate(
            calibrated,
            valid_df,
            threshold=threshold,
            label_column=label_column,
            feature_names=names,
            base_model=classifier,
        )

    metrics = evaluate(
        calibrated,
        test_df,
        threshold=threshold,
        label_column=label_column,
        feature_names=names,
        base_model=classifier,
    )

    now = datetime.now(tz=UTC)
    version = now.strftime("%Y%m%d%H%M%S")
    metadata: dict[str, Any] = {
        "name": "codelens-defect-predictor",
        "version": version,
        "trained_at": now.isoformat(),
        "feature_names": names,
        "label_column": label_column,
        "n_samples": len(frame),
        "n_train": len(train_df),
        "n_valid": len(valid_df),
        "n_test": len(test_df),
        "positive_rate": float(frame[label_column].mean()),
        "scale_pos_weight": scale_pos_weight,
        "split_strategy": strategy,
        "test_size": float(test_size),
        "random_state": int(random_state),
        "calibration": calibration_method,
        "threshold": float(threshold),
        "best_iteration": best_iteration,
        "params": {
            key: value
            for key, value in classifier.get_params().items()
            if isinstance(value, (int, float, str, bool)) or value is None
        },
        "metrics": metrics,
        "validation_metrics": validation_metrics,
        "warnings": warnings,
        "environment": {
            "python": platform.python_version(),
            "xgboost": getattr(xgb, "__version__", "unknown"),
            "scikit_learn": sklearn.__version__,
            "pandas": pd.__version__,
            "numpy": np.__version__,
        },
    }

    entry = registry.save_model(
        calibrated,
        metadata,
        out_dir,
        base_model=classifier,
        feature_names=names,
    )

    report = TrainingReport(
        version=version,
        trained_at=metadata["trained_at"],
        model_path=str(entry.model_path),
        metadata_path=str(entry.metadata_path or ""),
        n_samples=len(frame),
        n_train=len(train_df),
        n_valid=len(valid_df),
        n_test=len(test_df),
        n_features=len(names),
        positive_rate=float(frame[label_column].mean()),
        scale_pos_weight=scale_pos_weight,
        split_strategy=strategy,
        calibration=calibration_method,
        threshold=float(threshold),
        best_iteration=best_iteration,
        metrics=metrics,
        validation_metrics=validation_metrics,
        feature_importances=list(metrics.get("feature_importances") or []),
        warnings=warnings,
    )
    logger.info("trained model %s -> %s", version, entry.model_path)
    return report
