"""CodeLens AI — machine-learning package.

``codelens_ml`` turns Git history into a labelled defect-prediction dataset, trains a
calibrated XGBoost classifier on it, and serves a probability back to the CodeLens risk
engine. It is a standalone, installable package: it never imports ``app.*``, so it can be
used from the API process, the Celery workers, a notebook or the ``codelens-ml`` CLI.

Package-level surface (cheap to import — pandas/numpy only)::

    from codelens_ml import (
        FEATURE_NAMES, build_feature_frame, features_from_signals,   # features
        DefectPredictor,                                             # inference
        latest_model_path, list_models, save_model,                  # registry
        build_dataset_from_git, label_bug_inducing,                  # dataset (lazy)
        TrainingReport, format_report,                               # reporting (lazy)
    )

``build_dataset_from_git``, ``label_bug_inducing``, ``TrainingReport`` and
``format_report`` are resolved lazily through :pep:`562` module ``__getattr__`` so that
merely importing the package — which the backend does on every worker boot — does not
pull in scikit-learn or xgboost.

The two heavy *verbs* are deliberately **not** re-exported here, because their names
collide with the submodules that define them (``codelens_ml.train`` the module vs
``train`` the function). Import them from their modules::

    from codelens_ml.train import train
    from codelens_ml.evaluate import evaluate
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from codelens_ml.features import (
    FEATURE_DEFAULTS,
    FEATURE_NAMES,
    LABEL_COLUMN,
    build_feature_frame,
    change_entropy,
    coerce_features,
    ensure_feature_frame,
    feature_vector,
    features_from_signals,
    shannon_entropy,
)
from codelens_ml.predict import DefectPredictor
from codelens_ml.registry import (
    MODEL_DIR,
    ModelEntry,
    latest_model_path,
    list_models,
    resolve_model_dir,
    save_model,
)

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    from codelens_ml.dataset import build_dataset_from_git, label_bug_inducing
    from codelens_ml.evaluate import format_report
    from codelens_ml.train import TrainingReport

__version__ = "0.1.0"

__all__ = [
    "FEATURE_DEFAULTS",
    "FEATURE_NAMES",
    "LABEL_COLUMN",
    "MODEL_DIR",
    "DefectPredictor",
    "ModelEntry",
    "TrainingReport",
    "__version__",
    "build_dataset_from_git",
    "build_feature_frame",
    "change_entropy",
    "coerce_features",
    "ensure_feature_frame",
    "feature_vector",
    "features_from_signals",
    "format_report",
    "label_bug_inducing",
    "latest_model_path",
    "list_models",
    "resolve_model_dir",
    "save_model",
    "shannon_entropy",
]

# name -> defining module, for the lazy re-exports below. Names that collide with a
# submodule of this package must never appear here: the import system binds the submodule
# onto the package as soon as it is imported, which would silently shadow the function.
_LAZY_EXPORTS: dict[str, str] = {
    "build_dataset_from_git": "codelens_ml.dataset",
    "label_bug_inducing": "codelens_ml.dataset",
    "format_report": "codelens_ml.evaluate",
    "TrainingReport": "codelens_ml.train",
}


def __getattr__(name: str) -> Any:
    """Resolve the heavy dataset/training exports on first access."""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    """Include the lazily-resolved exports in ``dir(codelens_ml)``."""
    return sorted(set(globals()) | set(_LAZY_EXPORTS))
