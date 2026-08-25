"""Optional machine-learning layer: the defect-probability predictor.

Everything in this package is *additive*. CodeLens is a deterministic analysis product
(ADR-0008); the model trained by the ``codelens_ml`` package contributes at most a
tie-breaking nudge to a score the rules already produced, capped at
:data:`app.services.risk.engine.ML_MAX_SHIFT` points so the verdict stays explainable.

Consequently this package is built to be absent. ``codelens_ml`` may not be installed, no
model may have been trained, and the artefact on disk may be corrupt — in every one of
those cases :meth:`~app.services.ml.predictor.DefectPredictor.predict` returns ``None``,
the risk engine skips the blend, and the analysis completes normally (build-contract
section 15). Nothing here raises.

Usage::

    from app.services.ml import predict_defect_probability

    probability = predict_defect_probability(signals)  # float | None
"""

from __future__ import annotations

from app.services.ml.predictor import (
    DefectPredictor,
    get_predictor,
    predict_defect_probability,
    reload,
)

__all__ = [
    "DefectPredictor",
    "get_predictor",
    "predict_defect_probability",
    "reload",
]
