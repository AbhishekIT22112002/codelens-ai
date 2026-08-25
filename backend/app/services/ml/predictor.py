"""Backend wrapper around the optional ``codelens_ml`` defect predictor.

The ML model is the one component of CodeLens that is genuinely optional (build-contract
section 15). The whole system — indexing, graph traversal, rule findings, risk scoring,
GitHub publishing — works with no model on disk and no ``codelens_ml`` installed. This
module is the boundary that makes that true:

* the import of ``codelens_ml`` is guarded, so an image built without the ML extra still
  starts;
* :meth:`DefectPredictor.predict` returns ``None`` rather than raising on *any* failure —
  a missing package, a missing artefact, a corrupt joblib file, a feature mismatch, an
  estimator that throws;
* the loaded model is cached in a module-level singleton, because loading is the expensive
  part and a Celery worker scores many pull requests per process.

When ``predict`` returns ``None`` the risk engine simply uses its deterministic score
alone (see :meth:`app.services.risk.engine.RiskEngine.score`), which is the score the
product is actually built on (ADR-0008). The model is a tie-breaker, never a dependency.

Training and evaluation live in the ``codelens_ml`` package; nothing here trains anything.
"""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.analysis.signals import AnalysisSignals

__all__ = ["DefectPredictor", "get_predictor", "predict_defect_probability", "reload"]

logger = get_logger(__name__)

#: Guards the module-level singleton. Celery's prefork workers are single-threaded, but
#: the FastAPI app serves DB-bound endpoints from a threadpool, and both import this.
_LOCK = threading.Lock()

#: The cached singleton, or ``None`` before the first :func:`get_predictor` call.
_SINGLETON: DefectPredictor | None = None


def _signals_to_mapping(signals: Any) -> dict[str, Any]:
    """Convert an :class:`AnalysisSignals`-like object into a plain dictionary.

    ``codelens_ml`` deliberately accepts only mappings so that it never imports ``app.*``,
    so this is the bridge. Dataclasses, Pydantic models, mappings and plain objects are all
    accepted, which means a persisted ``pr_analyses.signals`` JSONB blob can be scored
    exactly like a freshly built one.

    Args:
        signals: The signals object.

    Returns:
        A shallow mapping of signal name to value; ``{}`` when nothing could be read.
    """
    if signals is None:
        return {}
    if isinstance(signals, Mapping):
        return dict(signals)
    if dataclasses.is_dataclass(signals) and not isinstance(signals, type):
        try:
            # `asdict` deep-copies nested dataclasses (SignatureChange); the feature
            # builder ignores them, and the copy keeps this function side-effect free.
            return dataclasses.asdict(signals)
        except Exception:  # noqa: BLE001 - fall through to attribute scraping
            logger.debug("ml.signals.asdict_failed", exc_info=True)
    dump = getattr(signals, "model_dump", None)
    if callable(dump):
        try:
            result = dump()
            if isinstance(result, Mapping):
                return dict(result)
        except Exception:  # noqa: BLE001 - fall through to attribute scraping
            logger.debug("ml.signals.model_dump_failed", exc_info=True)
    try:
        return {
            name: getattr(signals, name)
            for name in dir(signals)
            if not name.startswith("_") and not callable(getattr(signals, name, None))
        }
    except Exception:  # noqa: BLE001 - a hostile object yields no features, not an error
        logger.debug("ml.signals.scrape_failed", exc_info=True)
        return {}


class DefectPredictor:
    """Scores :class:`AnalysisSignals` with the trained defect model, if there is one.

    Construction is cheap and never raises: it attempts the import and the model load, and
    records why it could not when it failed. Check :attr:`available` if you want to know,
    but you do not have to — :meth:`predict` returning ``None`` is the supported way to
    discover that no model is present.

    Example::

        predictor = get_predictor()
        probability = predictor.predict(signals)  # float in 0..1, or None
        breakdown = RiskEngine().score(signals, weights, thresholds, ml_probability=probability)
    """

    def __init__(self, model_path: str | Path | None = None) -> None:
        """Load the model, degrading to an unavailable predictor on any failure.

        Args:
            model_path: A ``model.joblib`` file or the directory holding one. ``None``
                (the default) uses ``codelens_ml``'s own registry, which honours
                ``$CODELENS_ML_MODEL_DIR``.
        """
        self._model_path = model_path
        self._impl: Any | None = None
        self._features_from_signals: Any | None = None
        self._error: str | None = None
        self._load()

    # -- loading -----------------------------------------------------------------------

    def _load(self) -> None:
        """Import ``codelens_ml`` and load the newest model. Never raises."""
        self._impl = None
        self._features_from_signals = None
        self._error = None
        try:
            from codelens_ml.features import features_from_signals
            from codelens_ml.predict import DefectPredictor as _MLDefectPredictor
        except ImportError as exc:
            self._error = f"codelens_ml is not installed: {exc}"
            logger.info("ml.predictor.package_missing", error=str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - a broken dependency tree must not crash
            self._error = f"codelens_ml could not be imported: {exc}"
            logger.warning("ml.predictor.import_failed", error=str(exc))
            return

        self._features_from_signals = features_from_signals
        try:
            impl = _MLDefectPredictor.load(self._model_path)
        except Exception as exc:  # noqa: BLE001 - `load` is documented not to raise, but
            # a future version might; an unavailable predictor is always an acceptable
            # outcome and a failed analysis never is.
            self._error = f"failed to load defect model: {exc}"
            logger.warning("ml.predictor.load_failed", error=str(exc))
            return

        if not getattr(impl, "available", False):
            self._error = getattr(impl, "error", None) or "no trained model on disk"
            logger.info("ml.predictor.no_model", reason=self._error)
            return

        self._impl = impl
        logger.info(
            "ml.predictor.loaded",
            version=getattr(impl, "version", None),
            model_path=str(getattr(impl, "model_path", "") or ""),
        )

    def reload(self) -> DefectPredictor:
        """Re-import and re-load the model in place.

        Useful after a training run has written a new artefact, and in tests that point
        ``$CODELENS_ML_MODEL_DIR`` somewhere new.

        Returns:
            ``self``, so the call can be chained.
        """
        self._load()
        return self

    # -- introspection -----------------------------------------------------------------

    @property
    def available(self) -> bool:
        """``True`` when a usable model is loaded and :meth:`predict` can return a number."""
        return self._impl is not None

    @property
    def error(self) -> str | None:
        """Why the predictor is unavailable, or ``None`` when it is available."""
        return self._error

    @property
    def version(self) -> str | None:
        """Version string of the loaded model, or ``None``."""
        if self._impl is None:
            return None
        version = getattr(self._impl, "version", None)
        return str(version) if version is not None else None

    def describe(self) -> dict[str, Any]:
        """Return a small JSON-serialisable status dictionary for ``/health/ready``.

        Returns:
            ``{"available", "version", "model_path", ...}``; always includes
            ``"available"`` and ``"error"`` even when the package is absent.
        """
        if self._impl is None:
            return {"available": False, "version": None, "error": self._error}
        describe = getattr(self._impl, "describe", None)
        if callable(describe):
            try:
                result = describe()
                if isinstance(result, Mapping):
                    return dict(result)
            except Exception:  # noqa: BLE001 - a status probe must never raise
                logger.debug("ml.predictor.describe_failed", exc_info=True)
        return {"available": True, "version": self.version, "error": None}

    # -- scoring -----------------------------------------------------------------------

    def predict(self, signals: AnalysisSignals) -> float | None:
        """Return the probability that this change introduces a defect.

        Args:
            signals: The deterministic evidence bundle for the pull request. Anything
                :func:`_signals_to_mapping` understands is accepted, including a
                ``SignalsRead`` model or the raw ``pr_analyses.signals`` mapping.

        Returns:
            A probability in ``0.0..1.0``, or ``None`` when no model is available or
            inference failed. **This method never raises.**
        """
        if self._impl is None or self._features_from_signals is None:
            return None
        try:
            mapping = _signals_to_mapping(signals)
            if not mapping:
                logger.debug("ml.predictor.empty_signals")
                return None
            features = self._features_from_signals(mapping)
            probability = self._impl.predict_one(features)
        except Exception:  # noqa: BLE001 - inference must never fail an analysis
            logger.warning("ml.predictor.prediction_failed", exc_info=True)
            return None

        if probability is None:
            return None
        try:
            value = float(probability)
        except (TypeError, ValueError):
            logger.warning("ml.predictor.non_numeric_probability", value=repr(probability))
            return None
        if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
            logger.warning("ml.predictor.non_finite_probability", value=repr(probability))
            return None
        return min(max(value, 0.0), 1.0)


def get_predictor(model_path: str | Path | None = None) -> DefectPredictor:
    """Return the cached process-wide predictor, constructing it on first use.

    Args:
        model_path: Only honoured when the singleton does not exist yet; use
            :func:`reload` to point an existing singleton somewhere else.

    Returns:
        The shared :class:`DefectPredictor`. Always a usable object — check
        :attr:`DefectPredictor.available` or just call
        :meth:`~DefectPredictor.predict` and handle ``None``.
    """
    global _SINGLETON  # noqa: PLW0603 - a deliberate process-wide cache
    if _SINGLETON is None:
        with _LOCK:
            if _SINGLETON is None:
                _SINGLETON = DefectPredictor(model_path)
    return _SINGLETON


def reload(model_path: str | Path | None = None) -> DefectPredictor:
    """Discard the cached predictor and load the model again.

    Args:
        model_path: Optional artefact path for the new singleton.

    Returns:
        The freshly loaded predictor.
    """
    global _SINGLETON  # noqa: PLW0603 - a deliberate process-wide cache
    with _LOCK:
        _SINGLETON = DefectPredictor(model_path)
        return _SINGLETON


def predict_defect_probability(signals: AnalysisSignals) -> float | None:
    """Score ``signals`` with the cached predictor.

    Convenience wrapper for the orchestrator, which wants one call and a ``float | None``.

    Args:
        signals: The deterministic evidence bundle.

    Returns:
        A probability in ``0..1``, or ``None`` when no model is available.
    """
    return get_predictor().predict(signals)
