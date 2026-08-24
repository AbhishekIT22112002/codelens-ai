"""Inference for the CodeLens defect predictor.

Graceful degradation is a hard requirement (build-contract section 15): when no model has
been trained, when the artefact on disk is corrupt, or when ``xgboost`` is not installed,
:class:`DefectPredictor` must degrade to ``available = False`` and return ``None`` — the
risk engine then falls back to the deterministic score alone. **No method on this class
raises.**
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from codelens_ml import registry
from codelens_ml.features import FEATURE_NAMES, build_feature_frame

logger = logging.getLogger(__name__)

__all__ = ["DefectPredictor"]

_DEFAULT_TOP_N = 10


class DefectPredictor:
    """Loads a trained model and scores ``AnalysisSignals``-shaped feature dictionaries.

    Typical use from the backend::

        predictor = DefectPredictor.load()
        if predictor.available:
            probability = predictor.predict_one(features_from_signals(signals))

    An instance is cheap to keep around; loading is the expensive part, so callers should
    cache the object (the backend does so in ``app.services.ml.predictor``).
    """

    def __init__(
        self,
        *,
        model: Any | None = None,
        base_model: Any | None = None,
        feature_names: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        model_path: Path | None = None,
        error: str | None = None,
    ) -> None:
        self._model = model
        self._base_model = base_model
        self._feature_names: list[str] = (
            [str(name) for name in feature_names] if feature_names else list(FEATURE_NAMES)
        )
        self._metadata: dict[str, Any] = dict(metadata or {})
        self._model_path = model_path
        self._error = error
        self._booster: Any | None = None
        self._booster_resolved = False

    # -- construction ------------------------------------------------------------------

    @classmethod
    def load(cls, path: str | Path | None = None) -> DefectPredictor:
        """Load the model at ``path``, or the newest one in the registry.

        ``path`` may be a ``model.joblib`` file or the directory containing it. Never
        raises: on any failure an *unavailable* predictor is returned and the reason is
        logged and exposed through :attr:`error`.
        """
        try:
            bundle, resolved = registry.load_bundle(path)
        except FileNotFoundError as exc:
            logger.info("defect model unavailable: %s", exc)
            return cls(error=str(exc))
        except Exception as exc:  # noqa: BLE001 - degrade on corrupt artefacts too
            logger.warning("failed to load defect model from %s: %s", path, exc)
            return cls(error=str(exc))

        model = bundle.get("model")
        if model is None or not (
            hasattr(model, "predict_proba") or hasattr(model, "predict")
        ):
            message = f"artefact at {resolved} does not contain a usable estimator"
            logger.warning(message)
            return cls(error=message, model_path=resolved)

        metadata = bundle.get("metadata") or {}
        logger.info(
            "loaded defect model %s (version=%s) from %s",
            metadata.get("name", "codelens-defect-predictor"),
            metadata.get("version", "unknown"),
            resolved,
        )
        return cls(
            model=model,
            base_model=bundle.get("base_model"),
            feature_names=bundle.get("feature_names"),
            metadata=metadata,
            model_path=resolved,
        )

    # -- introspection -----------------------------------------------------------------

    @property
    def available(self) -> bool:
        """``True`` when a usable model is loaded."""
        return self._model is not None

    @property
    def error(self) -> str | None:
        """Why the predictor is unavailable, or ``None``."""
        return self._error

    @property
    def feature_names(self) -> list[str]:
        """Feature order the loaded model was trained with."""
        return list(self._feature_names)

    @property
    def metadata(self) -> dict[str, Any]:
        """Metadata persisted alongside the model."""
        return dict(self._metadata)

    @property
    def model_path(self) -> Path | None:
        """Path of the loaded artefact, if any."""
        return self._model_path

    @property
    def version(self) -> str | None:
        """Trained model version string, if known."""
        version = self._metadata.get("version")
        return str(version) if version is not None else None

    @property
    def threshold(self) -> float:
        """Operating threshold chosen at training time (default ``0.5``)."""
        try:
            return float(self._metadata.get("threshold", 0.5))
        except (TypeError, ValueError):
            return 0.5

    def describe(self) -> dict[str, Any]:
        """Return a small JSON-serialisable status dictionary (handy for /health)."""
        return {
            "available": self.available,
            "version": self.version,
            "model_path": str(self._model_path) if self._model_path else None,
            "trained_at": self._metadata.get("trained_at"),
            "calibration": self._metadata.get("calibration"),
            "threshold": self.threshold,
            "n_features": len(self._feature_names),
            "error": self._error,
        }

    # -- scoring -----------------------------------------------------------------------

    def _frame(self, records: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
        frame = build_feature_frame(records)
        if self._feature_names != FEATURE_NAMES:
            # Older artefacts may have been trained on a different ordering; reindex so
            # the estimator always sees the columns it expects.
            for name in self._feature_names:
                if name not in frame.columns:
                    frame[name] = 0.0
            frame = frame[self._feature_names]
        return frame

    def _raw_probabilities(self, frame: pd.DataFrame) -> np.ndarray | None:
        model = self._model
        if model is None:
            return None
        try:
            if hasattr(model, "predict_proba"):
                proba = np.asarray(model.predict_proba(frame), dtype=float)
                values = proba[:, 1] if proba.ndim == 2 and proba.shape[1] >= 2 else proba.ravel()
            else:
                values = np.asarray(model.predict(frame), dtype=float).ravel()
        except Exception as exc:  # noqa: BLE001 - inference must never break analysis
            logger.warning("defect prediction failed: %s", exc)
            return None
        return values

    def predict_one(self, features: Mapping[str, Any]) -> float | None:
        """Return the defect probability in ``[0, 1]`` for one feature dictionary.

        Returns ``None`` when no model is loaded or inference fails.
        """
        results = self.predict_batch([features])
        return results[0] if results else None

    #: Alias kept so callers can use the same verb as the backend service wrapper.
    def predict(self, features: Mapping[str, Any]) -> float | None:
        """Alias of :meth:`predict_one`."""
        return self.predict_one(features)

    def predict_batch(
        self, features: Sequence[Mapping[str, Any]]
    ) -> list[float | None]:
        """Score a batch of feature dictionaries.

        Always returns a list of the same length as ``features``; entries are ``None``
        when the model is unavailable or a value is not a finite probability.
        """
        records = list(features)
        if not records:
            return []
        if not self.available:
            return [None] * len(records)

        try:
            frame = self._frame(records)
        except Exception as exc:  # noqa: BLE001 - malformed input must not raise
            logger.warning("failed to build feature frame: %s", exc)
            return [None] * len(records)

        values = self._raw_probabilities(frame)
        if values is None or len(values) != len(records):
            if values is not None:
                logger.warning(
                    "defect model returned %s scores for %s rows", len(values), len(records)
                )
            return [None] * len(records)

        results: list[float | None] = []
        for value in values:
            number = float(value)
            if not math.isfinite(number):
                results.append(None)
            else:
                results.append(min(max(number, 0.0), 1.0))
        return results

    # -- explanation -------------------------------------------------------------------

    def _get_booster(self) -> Any | None:
        if self._booster_resolved:
            return self._booster
        self._booster_resolved = True
        try:
            from codelens_ml.evaluate import find_booster

            self._booster = find_booster(self._model, self._base_model)
        except Exception as exc:  # noqa: BLE001 - explanations are best-effort
            logger.debug("booster lookup failed: %s", exc)
            self._booster = None
        return self._booster

    def _global_importances(self, top_n: int) -> list[tuple[str, float]]:
        try:
            from codelens_ml.evaluate import gain_importances

            return gain_importances(
                self._model,
                self._feature_names,
                base_model=self._base_model,
                top_n=top_n,
            )
        except Exception as exc:  # noqa: BLE001 - explanations are best-effort
            logger.debug("global importance lookup failed: %s", exc)
            return []

    def explain(
        self,
        features: Mapping[str, Any],
        *,
        top_n: int = _DEFAULT_TOP_N,
    ) -> list[tuple[str, float]]:
        """Return per-feature contributions for ``features``, largest magnitude first.

        Uses the booster's exact ``pred_contribs`` (TreeSHAP) when an XGBoost model is
        reachable — the values are log-odds contributions that sum, with the bias term,
        to the raw margin. Falls back to the model's *global* gain importances when the
        booster is unavailable, and to an empty list when the predictor is unavailable.
        Never raises.
        """
        if not self.available:
            return []

        booster = self._get_booster()
        if booster is not None:
            try:
                import xgboost as xgb

                frame = self._frame([features])
                matrix = xgb.DMatrix(frame)
                contributions = np.asarray(
                    booster.predict(matrix, pred_contribs=True), dtype=float
                )
                if contributions.ndim == 2 and contributions.shape[1] >= len(
                    self._feature_names
                ):
                    row = contributions[0]
                    pairs = [
                        (name, float(row[index]))
                        for index, name in enumerate(self._feature_names)
                        if index < row.size
                    ]
                    pairs.sort(key=lambda item: abs(item[1]), reverse=True)
                    return pairs[: max(int(top_n), 0)]
            except Exception as exc:  # noqa: BLE001 - fall back, never raise
                logger.debug("pred_contribs explanation failed: %s", exc)

        return self._global_importances(max(int(top_n), 0))
