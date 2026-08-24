"""Tests for the feature contract shared by training and inference.

These tests must pass with no trained model on disk and with no network access.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import pandas as pd
import pytest

from codelens_ml.features import (
    FEATURE_DEFAULTS,
    FEATURE_NAMES,
    build_feature_frame,
    change_entropy,
    coerce_features,
    ensure_feature_frame,
    feature_vector,
    features_from_signals,
    shannon_entropy,
)

# The exact, normative ordering from build-contract section 11. Duplicated here on
# purpose: this test is the tripwire that catches an accidental reordering.
CONTRACT_FEATURE_NAMES = [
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


def test_feature_names_match_the_contract_exactly():
    assert FEATURE_NAMES == CONTRACT_FEATURE_NAMES
    assert len(FEATURE_NAMES) == 17
    assert len(set(FEATURE_NAMES)) == len(FEATURE_NAMES)


def test_feature_defaults_cover_every_feature():
    assert set(FEATURE_DEFAULTS) == set(FEATURE_NAMES)
    assert FEATURE_DEFAULTS["author_count"] == 1.0
    assert FEATURE_DEFAULTS["lines_added"] == 0.0


# --------------------------------------------------------------------------------------
# entropy
# --------------------------------------------------------------------------------------


def test_shannon_entropy_of_uniform_distribution_is_log2_n():
    assert shannon_entropy([1, 1, 1, 1]) == pytest.approx(2.0)
    assert shannon_entropy([5, 5]) == pytest.approx(1.0)


def test_shannon_entropy_of_a_single_file_is_zero():
    assert shannon_entropy([42]) == 0.0
    assert shannon_entropy([]) == 0.0
    assert shannon_entropy([0, 0]) == 0.0


def test_shannon_entropy_is_lower_for_a_concentrated_change():
    concentrated = shannon_entropy([100, 1, 1, 1])
    spread = shannon_entropy([25, 25, 25, 25])
    assert 0.0 < concentrated < spread


def test_change_entropy_accepts_mappings_of_add_delete_counts():
    distribution = {
        "a.py": {"additions": 10, "deletions": 0},
        "b.py": {"additions": 5, "deletions": 5},
    }
    assert change_entropy(distribution) == pytest.approx(1.0)
    assert change_entropy({"a.py": 3, "b.py": 3, "c.py": 3, "d.py": 3}) == pytest.approx(2.0)


# --------------------------------------------------------------------------------------
# build_feature_frame
# --------------------------------------------------------------------------------------


def test_build_feature_frame_emits_columns_in_contract_order():
    frame = build_feature_frame([{"lines_added": 3}])
    assert list(frame.columns) == FEATURE_NAMES
    assert len(frame) == 1
    assert frame.dtypes.eq("float64").all()


def test_build_feature_frame_applies_safe_defaults_for_missing_keys():
    frame = build_feature_frame([{}])
    row = frame.iloc[0]
    assert row["lines_added"] == 0.0
    assert row["author_count"] == 1.0
    assert row["entropy"] == 0.0
    assert not frame.isna().to_numpy().any()


def test_build_feature_frame_tolerates_garbage_values():
    frame = build_feature_frame(
        [
            {
                "lines_added": None,
                "lines_removed": "not-a-number",
                "files_changed": float("nan"),
                "max_complexity": float("inf"),
                "fan_in": "12",
                "is_weekend": True,
                "hour_of_day": 99,
                "test_ratio": 3.5,
            }
        ]
    )
    row = frame.iloc[0]
    assert row["lines_added"] == 0.0
    assert row["lines_removed"] == 0.0
    assert row["files_changed"] == 0.0
    assert row["max_complexity"] == 0.0
    assert row["fan_in"] == 12.0
    assert row["is_weekend"] == 1.0
    assert row["hour_of_day"] == 23.0
    assert row["test_ratio"] == 1.0


def test_build_feature_frame_on_empty_input_keeps_the_schema():
    frame = build_feature_frame([])
    assert list(frame.columns) == FEATURE_NAMES
    assert frame.empty


def test_build_feature_frame_derives_entropy_from_a_distribution():
    frame = build_feature_frame(
        [{"files_changed": 4, "per_file_changes": {"a": 1, "b": 1, "c": 1, "d": 1}}]
    )
    assert frame.iloc[0]["entropy"] == pytest.approx(2.0)


def test_build_feature_frame_falls_back_to_uniform_entropy():
    frame = build_feature_frame([{"files_changed": 8}])
    assert frame.iloc[0]["entropy"] == pytest.approx(math.log2(8))


def test_explicit_entropy_wins_over_derivation():
    frame = build_feature_frame([{"files_changed": 8, "entropy": 0.25}])
    assert frame.iloc[0]["entropy"] == pytest.approx(0.25)


def test_multiple_records_preserve_row_order():
    frame = build_feature_frame([{"lines_added": 1}, {"lines_added": 2}, {"lines_added": 3}])
    assert frame["lines_added"].tolist() == [1.0, 2.0, 3.0]


# --------------------------------------------------------------------------------------
# coerce_features / feature_vector / ensure_feature_frame
# --------------------------------------------------------------------------------------


def test_coerce_features_returns_every_feature_key():
    coerced = coerce_features({"lines_added": 7})
    assert list(coerced) == FEATURE_NAMES
    assert all(isinstance(value, float) for value in coerced.values())


def test_feature_vector_matches_the_column_order():
    record = {name: float(index) for index, name in enumerate(FEATURE_NAMES)}
    vector = feature_vector(record)
    assert len(vector) == len(FEATURE_NAMES)
    assert vector[FEATURE_NAMES.index("lines_added")] == 0.0
    assert vector[FEATURE_NAMES.index("files_changed")] == 2.0


def test_ensure_feature_frame_adds_missing_columns_and_drops_extras():
    raw = pd.DataFrame(
        {
            "lines_added": [10, 20],
            "bug_introduced": [0, 1],
            "commit_sha": ["a", "b"],
            "hour_of_day": [None, 5],
        }
    )
    frame = ensure_feature_frame(raw)
    assert list(frame.columns) == FEATURE_NAMES
    assert frame["lines_added"].tolist() == [10.0, 20.0]
    assert frame["hour_of_day"].tolist() == [0.0, 5.0]
    assert frame["author_count"].tolist() == [1.0, 1.0]
    assert not frame.isna().to_numpy().any()


def test_ensure_feature_frame_replaces_infinities():
    raw = pd.DataFrame({"fan_in": [float("inf"), float("-inf"), 4.0]})
    frame = ensure_feature_frame(raw)
    assert frame["fan_in"].tolist() == [0.0, 0.0, 4.0]


# --------------------------------------------------------------------------------------
# features_from_signals — the backend bridge
# --------------------------------------------------------------------------------------


def analysis_signals_dict() -> dict[str, object]:
    """A dict shaped exactly like ``app.services.analysis.signals.AnalysisSignals``."""
    return {
        "files_changed": 8,
        "lines_added": 210,
        "lines_removed": 64,
        "symbols_changed": 5,
        "symbols_affected": 31,
        "direct_dependents": 4,
        "indirect_dependents": 13,
        "apis_affected": 2,
        "tests_affected": 6,
        "tests_changed": 0,
        "max_complexity": 17,
        "avg_complexity": 6.25,
        "complexity_delta": 3,
        "max_fan_in": 27,
        "cycles_touched": 1,
        "churn_score": 12.0,
        "hotspot_score": 0.72,
        "test_coverage_ratio": 0.62,
        "missing_test_symbols": ["calculate_draft"],
        "security_findings": 1,
        "critical_security_findings": 0,
        "vulnerable_dependencies": 2,
        "signature_changes": [{"symbol": "calculate_draft"}],
        "deleted_public_symbols": [],
        "blast_radius": 31,
    }


def test_features_from_signals_returns_exactly_the_feature_names():
    features = features_from_signals(analysis_signals_dict())
    assert list(features) == FEATURE_NAMES
    assert all(isinstance(value, float) for value in features.values())
    assert all(math.isfinite(value) for value in features.values())


def test_features_from_signals_maps_the_direct_fields():
    features = features_from_signals(analysis_signals_dict())
    assert features["lines_added"] == 210.0
    assert features["lines_removed"] == 64.0
    assert features["files_changed"] == 8.0
    assert features["symbols_changed"] == 5.0
    assert features["max_complexity"] == 17.0
    assert features["avg_complexity"] == pytest.approx(6.25)
    assert features["blast_radius"] == 31.0
    assert features["test_ratio"] == pytest.approx(0.62)


def test_features_from_signals_applies_the_documented_approximations():
    features = features_from_signals(analysis_signals_dict())
    # fan_in <- max_fan_in
    assert features["fan_in"] == 27.0
    # fan_out <- symbols_affected - symbols_changed
    assert features["fan_out"] == 26.0
    # dependency_count <- direct_dependents + indirect_dependents
    assert features["dependency_count"] == 17.0
    # both churn windows fall back to the aggregate churn_score
    assert features["churn_30d"] == 12.0
    assert features["churn_90d"] == 12.0
    # a PR always has at least one author
    assert features["author_count"] == 1.0


def test_features_from_signals_prefers_explicit_overrides():
    signals = analysis_signals_dict()
    signals.update(
        {
            "fan_in": 3,
            "fan_out": 9,
            "dependency_count": 40,
            "churn_30d": 5,
            "churn_90d": 11,
            "author_count": 4,
        }
    )
    features = features_from_signals(signals)
    assert features["fan_in"] == 3.0
    assert features["fan_out"] == 9.0
    assert features["dependency_count"] == 40.0
    assert features["churn_30d"] == 5.0
    assert features["churn_90d"] == 11.0
    assert features["author_count"] == 4.0


def test_features_from_signals_derives_time_features_from_a_timestamp():
    signals = analysis_signals_dict()
    signals["committed_at"] = "2025-01-04T21:30:00+00:00"  # a Saturday
    features = features_from_signals(signals)
    assert features["is_weekend"] == 1.0
    assert features["hour_of_day"] == 21.0

    signals["committed_at"] = "2025-01-07T09:00:00Z"  # a Tuesday
    features = features_from_signals(signals)
    assert features["is_weekend"] == 0.0
    assert features["hour_of_day"] == 9.0


def test_features_from_signals_uses_the_now_override_when_no_timestamp_exists():
    now = datetime(2025, 3, 9, 14, 5, tzinfo=UTC)  # a Sunday
    features = features_from_signals(analysis_signals_dict(), now=now)
    assert features["is_weekend"] == 1.0
    assert features["hour_of_day"] == 14.0


def test_features_from_signals_computes_entropy_from_a_distribution():
    signals = analysis_signals_dict()
    signals["per_file_changes"] = {"a.py": 10, "b.py": 10, "c.py": 10, "d.py": 10}
    features = features_from_signals(signals)
    assert features["entropy"] == pytest.approx(2.0)


def test_features_from_signals_entropy_falls_back_to_log2_files_changed():
    features = features_from_signals(analysis_signals_dict())
    assert features["entropy"] == pytest.approx(math.log2(8))


def test_features_from_signals_handles_an_empty_dict():
    features = features_from_signals({})
    assert list(features) == FEATURE_NAMES
    assert features["files_changed"] == 0.0
    assert features["author_count"] == 1.0
    assert features["entropy"] == 0.0


def test_features_module_never_imports_the_backend():
    import inspect

    from codelens_ml import features as module

    source = inspect.getsource(module)
    for line in source.splitlines():
        stripped = line.strip()
        assert not stripped.startswith(("import app", "from app "))
        assert not stripped.startswith("from app.")
