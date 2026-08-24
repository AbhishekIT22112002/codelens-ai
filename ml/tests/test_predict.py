"""Tests for :class:`codelens_ml.predict.DefectPredictor`.

The whole point of these tests is the graceful-degradation contract (build-contract
section 15): with **no trained model on disk** and **no network**, loading must succeed,
``available`` must be ``False``, and every scoring method must return ``None`` / ``[]``
instead of raising. A small scikit-learn model is trained in-process (deterministic, no
I/O beyond the tmp dir) to cover the happy path without requiring an XGBoost artefact.
"""

from __future__ import annotations

import json

import joblib
import numpy as np
import pandas as pd
import pytest
from sklearn.tree import DecisionTreeClassifier

from codelens_ml import registry
from codelens_ml.features import FEATURE_NAMES
from codelens_ml.predict import DefectPredictor

SAMPLE_FEATURES: dict[str, float] = {
    "lines_added": 210.0,
    "lines_removed": 64.0,
    "files_changed": 8.0,
    "symbols_changed": 5.0,
    "max_complexity": 17.0,
    "avg_complexity": 6.25,
    "fan_in": 27.0,
    "fan_out": 26.0,
    "dependency_count": 17.0,
    "churn_30d": 12.0,
    "churn_90d": 30.0,
    "author_count": 3.0,
    "test_ratio": 0.62,
    "blast_radius": 31.0,
    "is_weekend": 1.0,
    "hour_of_day": 21.0,
    "entropy": 2.5,
}


@pytest.fixture()
def empty_model_dir(tmp_path, monkeypatch):
    """Point the registry at an empty directory so no model can be discovered."""
    directory = tmp_path / "models"
    directory.mkdir()
    monkeypatch.setenv(registry.ENV_MODEL_DIR, str(directory))
    return directory


def _make_training_frame(n_rows: int = 80) -> tuple[pd.DataFrame, np.ndarray]:
    rng = np.random.default_rng(0)
    data = {name: rng.random(n_rows) * 10.0 for name in FEATURE_NAMES}
    frame = pd.DataFrame(data, columns=FEATURE_NAMES)
    labels = (frame["lines_added"] + frame["fan_in"] > 10.0).astype(int).to_numpy()
    return frame, labels


@pytest.fixture()
def trained_model_dir(tmp_path, monkeypatch):
    """Write a real (tiny, deterministic) sklearn bundle in the registry layout."""
    directory = tmp_path / "models"
    directory.mkdir()
    frame, labels = _make_training_frame()
    classifier = DecisionTreeClassifier(max_depth=3, random_state=0).fit(frame, labels)

    metadata = {
        "name": "codelens-defect-predictor",
        "version": "20250101000000",
        "trained_at": "2025-01-01T00:00:00+00:00",
        "feature_names": FEATURE_NAMES,
        "calibration": "sigmoid",
        "threshold": 0.35,
        "metrics": {"roc_auc": 0.9},
    }
    model_path, metadata_path = registry.model_paths(directory)
    joblib.dump(
        {
            "model": classifier,
            "base_model": None,
            "feature_names": list(FEATURE_NAMES),
            "metadata": metadata,
        },
        model_path,
    )
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    monkeypatch.setenv(registry.ENV_MODEL_DIR, str(directory))
    return directory


# --------------------------------------------------------------------------------------
# Degradation: no model on disk
# --------------------------------------------------------------------------------------


def test_load_without_a_model_returns_an_unavailable_predictor(empty_model_dir):
    predictor = DefectPredictor.load()
    assert predictor.available is False
    assert predictor.error
    assert predictor.model_path is None
    assert predictor.version is None


def test_predict_one_returns_none_when_no_model_exists(empty_model_dir):
    predictor = DefectPredictor.load()
    assert predictor.predict_one(SAMPLE_FEATURES) is None
    assert predictor.predict(SAMPLE_FEATURES) is None


def test_predict_batch_preserves_length_when_unavailable(empty_model_dir):
    predictor = DefectPredictor.load()
    results = predictor.predict_batch([SAMPLE_FEATURES, {}, {"lines_added": 1}])
    assert results == [None, None, None]


def test_predict_batch_on_empty_input_returns_empty_list(empty_model_dir):
    predictor = DefectPredictor.load()
    assert predictor.predict_batch([]) == []


def test_explain_returns_empty_list_when_unavailable(empty_model_dir):
    predictor = DefectPredictor.load()
    assert predictor.explain(SAMPLE_FEATURES) == []


def test_describe_reports_unavailability(empty_model_dir):
    described = DefectPredictor.load().describe()
    assert described["available"] is False
    assert described["version"] is None
    assert described["n_features"] == len(FEATURE_NAMES)
    assert described["error"]


def test_load_from_a_missing_explicit_path_does_not_raise(tmp_path):
    predictor = DefectPredictor.load(tmp_path / "nope" / "model.joblib")
    assert predictor.available is False
    assert predictor.predict_one(SAMPLE_FEATURES) is None


def test_load_from_a_corrupt_artefact_does_not_raise(tmp_path, monkeypatch):
    directory = tmp_path / "models"
    directory.mkdir()
    model_path, _ = registry.model_paths(directory)
    model_path.write_bytes(b"this is definitely not a joblib pickle")
    monkeypatch.setenv(registry.ENV_MODEL_DIR, str(directory))

    predictor = DefectPredictor.load()
    assert predictor.available is False
    assert predictor.error
    assert predictor.predict_one(SAMPLE_FEATURES) is None
    assert predictor.explain(SAMPLE_FEATURES) == []


def test_load_from_a_bundle_without_an_estimator_is_unavailable(tmp_path, monkeypatch):
    directory = tmp_path / "models"
    directory.mkdir()
    model_path, _ = registry.model_paths(directory)
    joblib.dump({"model": None, "feature_names": list(FEATURE_NAMES)}, model_path)
    monkeypatch.setenv(registry.ENV_MODEL_DIR, str(directory))

    predictor = DefectPredictor.load()
    assert predictor.available is False
    assert predictor.predict_batch([SAMPLE_FEATURES]) == [None]


def test_registry_reports_no_models_for_an_empty_directory(empty_model_dir):
    assert registry.latest_model_path() is None
    assert registry.list_models() == []


def test_registry_ignores_a_missing_directory(tmp_path, monkeypatch):
    monkeypatch.setenv(registry.ENV_MODEL_DIR, str(tmp_path / "does-not-exist"))
    assert registry.latest_model_path() is None
    assert registry.list_models() == []


# --------------------------------------------------------------------------------------
# Happy path with a real (non-XGBoost) estimator
# --------------------------------------------------------------------------------------


def test_load_discovers_the_model_in_the_registry(trained_model_dir):
    predictor = DefectPredictor.load()
    assert predictor.available is True
    assert predictor.error is None
    assert predictor.version == "20250101000000"
    assert predictor.threshold == pytest.approx(0.35)
    assert predictor.feature_names == FEATURE_NAMES
    assert predictor.model_path == registry.model_paths(trained_model_dir)[0]


def test_predict_one_returns_a_probability(trained_model_dir):
    probability = DefectPredictor.load().predict_one(SAMPLE_FEATURES)
    assert probability is not None
    assert 0.0 <= probability <= 1.0


def test_predict_one_tolerates_a_partial_feature_dict(trained_model_dir):
    probability = DefectPredictor.load().predict_one({"lines_added": 3})
    assert probability is not None
    assert 0.0 <= probability <= 1.0


def test_predict_one_tolerates_junk_values(trained_model_dir):
    probability = DefectPredictor.load().predict_one(
        {"lines_added": None, "fan_in": "oops", "entropy": float("inf")}
    )
    assert probability is not None
    assert 0.0 <= probability <= 1.0


def test_predict_batch_scores_every_row(trained_model_dir):
    predictor = DefectPredictor.load()
    results = predictor.predict_batch([SAMPLE_FEATURES, {}, {"lines_added": 500}])
    assert len(results) == 3
    assert all(value is not None and 0.0 <= value <= 1.0 for value in results)


def test_explain_falls_back_to_global_importances_without_a_booster(trained_model_dir):
    contributions = DefectPredictor.load().explain(SAMPLE_FEATURES, top_n=5)
    assert contributions
    assert len(contributions) <= 5
    names = [name for name, _ in contributions]
    assert set(names).issubset(set(FEATURE_NAMES))
    magnitudes = [abs(value) for _, value in contributions]
    assert magnitudes == sorted(magnitudes, reverse=True)


def test_describe_reports_availability(trained_model_dir):
    described = DefectPredictor.load().describe()
    assert described["available"] is True
    assert described["version"] == "20250101000000"
    assert described["calibration"] == "sigmoid"
    assert described["error"] is None


def test_registry_lists_the_saved_model(trained_model_dir):
    entries = registry.list_models()
    assert len(entries) == 1
    assert entries[0].version == "20250101000000"
    assert entries[0].metrics == {"roc_auc": 0.9}
    assert registry.latest_model_path() == entries[0].model_path


def test_registry_prefers_the_newest_versioned_subdirectory(tmp_path, monkeypatch):
    directory = tmp_path / "models"
    frame, labels = _make_training_frame(50)
    classifier = DecisionTreeClassifier(max_depth=2, random_state=0).fit(frame, labels)
    for version, trained_at in (
        ("20240101000000", "2024-01-01T00:00:00+00:00"),
        ("20250601000000", "2025-06-01T00:00:00+00:00"),
    ):
        registry.save_model(
            classifier,
            {"version": version, "trained_at": trained_at, "metrics": {}},
            directory / version,
        )
    monkeypatch.setenv(registry.ENV_MODEL_DIR, str(directory))

    entries = registry.list_models()
    assert [entry.version for entry in entries] == ["20250601000000", "20240101000000"]
    predictor = DefectPredictor.load()
    assert predictor.available is True
    assert predictor.version == "20250601000000"
