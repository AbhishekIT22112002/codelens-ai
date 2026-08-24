"""On-disk model registry for the CodeLens defect predictor.

A "model" on disk is a directory containing two files:

``model.joblib``
    A joblib bundle: ``{"model", "base_model", "feature_names", "metadata"}``. ``model``
    is the calibrated estimator used for scoring, ``base_model`` the raw XGBoost
    classifier kept for SHAP-style contribution explanations.
``metadata.json``
    A human/JSON readable copy of the bundle metadata (feature names, version,
    ``trained_at``, metrics, calibration method).

Directory resolution order (first match wins):

1. ``$CODELENS_ML_MODEL_DIR``
2. ``<package>/../models`` (i.e. ``ml/models`` in a source checkout), when it exists
3. ``./models`` relative to the current working directory
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "ENV_MODEL_DIR",
    "METADATA_FILENAME",
    "MODEL_DIR",
    "MODEL_FILENAME",
    "ModelEntry",
    "latest_model_path",
    "list_models",
    "load_bundle",
    "load_metadata",
    "model_paths",
    "normalize_bundle",
    "resolve_model_dir",
    "save_model",
]

ENV_MODEL_DIR = "CODELENS_ML_MODEL_DIR"
MODEL_FILENAME = "model.joblib"
METADATA_FILENAME = "metadata.json"


@dataclass(frozen=True, slots=True)
class ModelEntry:
    """A single model directory discovered by the registry."""

    directory: Path
    model_path: Path
    metadata_path: Path | None
    version: str | None
    trained_at: str | None
    metrics: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable view of the entry."""
        return {
            "directory": str(self.directory),
            "model_path": str(self.model_path),
            "metadata_path": str(self.metadata_path) if self.metadata_path else None,
            "version": self.version,
            "trained_at": self.trained_at,
            "metrics": self.metrics,
        }


def resolve_model_dir() -> Path:
    """Resolve the active model directory following the documented precedence.

    Re-reads the environment on every call so that tests (and long-lived workers whose
    configuration is reloaded) observe changes to ``$CODELENS_ML_MODEL_DIR``.
    """
    override = os.environ.get(ENV_MODEL_DIR)
    if override:
        return Path(override).expanduser()
    package_models = Path(__file__).resolve().parent.parent / "models"
    if package_models.is_dir():
        return package_models
    return Path.cwd() / "models"


#: Snapshot of :func:`resolve_model_dir` taken at import time. Prefer calling
#: :func:`resolve_model_dir` when the environment may change at runtime.
MODEL_DIR: Path = resolve_model_dir()


def model_paths(directory: str | Path) -> tuple[Path, Path]:
    """Return the ``(model.joblib, metadata.json)`` paths inside ``directory``."""
    base = Path(directory)
    return base / MODEL_FILENAME, base / METADATA_FILENAME


def load_metadata(path: str | Path) -> dict[str, Any]:
    """Load a ``metadata.json`` file, returning ``{}`` when it is missing or invalid."""
    metadata_path = Path(path)
    if metadata_path.is_dir():
        metadata_path = metadata_path / METADATA_FILENAME
    try:
        with metadata_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _entry_for(model_path: Path) -> ModelEntry:
    directory = model_path.parent
    metadata_path = directory / METADATA_FILENAME
    metadata = load_metadata(metadata_path) if metadata_path.is_file() else {}
    metrics = metadata.get("metrics")
    return ModelEntry(
        directory=directory,
        model_path=model_path,
        metadata_path=metadata_path if metadata_path.is_file() else None,
        version=metadata.get("version"),
        trained_at=metadata.get("trained_at"),
        metrics=metrics if isinstance(metrics, dict) else {},
    )


def _sort_key(entry: ModelEntry) -> tuple[str, float]:
    try:
        mtime = entry.model_path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (entry.trained_at or "", mtime)


def list_models(directory: str | Path | None = None) -> list[ModelEntry]:
    """List every model discoverable under ``directory`` (default: the resolved dir).

    Both layouts are supported: a flat ``<dir>/model.joblib`` and a versioned
    ``<dir>/<version>/model.joblib``. Results are sorted newest-first by
    ``metadata.trained_at`` and then by file mtime.
    """
    base = Path(directory) if directory is not None else resolve_model_dir()
    if not base.is_dir():
        return []

    entries: list[ModelEntry] = []
    flat = base / MODEL_FILENAME
    if flat.is_file():
        entries.append(_entry_for(flat))
    try:
        children = sorted(base.iterdir())
    except OSError:
        children = []
    for child in children:
        if not child.is_dir():
            continue
        nested = child / MODEL_FILENAME
        if nested.is_file():
            entries.append(_entry_for(nested))

    entries.sort(key=_sort_key, reverse=True)
    return entries


def latest_model_path(directory: str | Path | None = None) -> Path | None:
    """Return the newest ``model.joblib`` on disk, or ``None`` when none exists."""
    entries = list_models(directory)
    return entries[0].model_path if entries else None


def normalize_bundle(obj: Any, path: Path) -> dict[str, Any]:
    """Normalise anything joblib gave us into the canonical bundle dictionary.

    Accepts the canonical ``dict`` bundle as well as a bare estimator (which older or
    hand-built artefacts may contain) so that the predictor stays forgiving.
    """
    from codelens_ml.features import FEATURE_NAMES

    bundle: dict[str, Any] = dict(obj) if isinstance(obj, Mapping) else {"model": obj}

    model = bundle.get("model")
    if model is None:
        model = bundle.get("estimator") or bundle.get("classifier")
    bundle["model"] = model

    base_model = bundle.get("base_model") or bundle.get("raw_model")
    bundle["base_model"] = base_model

    metadata = bundle.get("metadata")
    if not isinstance(metadata, dict):
        metadata = load_metadata(path.parent / METADATA_FILENAME)
    bundle["metadata"] = metadata

    feature_names = bundle.get("feature_names") or metadata.get("feature_names")
    if not isinstance(feature_names, Sequence) or isinstance(feature_names, (str, bytes)):
        feature_names = list(FEATURE_NAMES)
    bundle["feature_names"] = [str(name) for name in feature_names]

    bundle["path"] = str(path)
    return bundle


def load_bundle(path: str | Path | None = None) -> tuple[dict[str, Any], Path]:
    """Load a model bundle from ``path`` (file or directory) or from the registry.

    Raises ``FileNotFoundError`` when nothing is on disk and propagates joblib errors —
    callers that must degrade gracefully (``DefectPredictor.load``) catch them.
    """
    import joblib

    if path is None:
        resolved = latest_model_path()
        if resolved is None:
            raise FileNotFoundError(
                f"no CodeLens model found under {resolve_model_dir()} "
                f"(set ${ENV_MODEL_DIR} to point at a model directory)"
            )
    else:
        resolved = Path(path)
        if resolved.is_dir():
            resolved = resolved / MODEL_FILENAME
    if not resolved.is_file():
        raise FileNotFoundError(f"model artefact not found: {resolved}")

    obj = joblib.load(resolved)
    return normalize_bundle(obj, resolved), resolved


def save_model(
    model: Any,
    metadata: Mapping[str, Any],
    out_dir: str | Path | None = None,
    *,
    base_model: Any | None = None,
    feature_names: Sequence[str] | None = None,
) -> ModelEntry:
    """Persist ``model`` + ``metadata`` as ``out_dir/model.joblib`` and ``metadata.json``.

    ``base_model`` is the uncalibrated XGBoost estimator; keeping it in the bundle lets
    :meth:`codelens_ml.predict.DefectPredictor.explain` use the booster's exact
    per-feature contributions instead of global importances.
    """
    import joblib

    from codelens_ml.features import FEATURE_NAMES

    target = Path(out_dir) if out_dir is not None else resolve_model_dir()
    target.mkdir(parents=True, exist_ok=True)
    model_path, metadata_path = model_paths(target)

    payload = dict(metadata)
    payload.setdefault("saved_at", datetime.now(tz=UTC).isoformat())
    names = list(feature_names) if feature_names is not None else list(FEATURE_NAMES)
    payload.setdefault("feature_names", names)

    bundle = {
        "model": model,
        "base_model": base_model,
        "feature_names": names,
        "metadata": payload,
    }
    joblib.dump(bundle, model_path, compress=3)
    with metadata_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, default=str)
        handle.write("\n")

    return _entry_for(model_path)
