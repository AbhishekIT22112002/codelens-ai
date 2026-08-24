# codelens-ml

Machine-learning package for **CodeLens AI** — the defect-probability model that sits
next to the deterministic risk engine.

> The ML model *predicts* risk. The LLM *explains* it. The deterministic risk engine is
> still the source of truth: when no model has been trained, `DefectPredictor` returns
> `None` and the risk score is computed from the deterministic signals alone
> (build-contract section 15).

`codelens_ml` is a standalone installable package. It **never imports `app.*`**, so it
works from the API process, a Celery worker, a notebook, or the `codelens-ml` CLI.

---

## Install

```bash
pip install -e ml            # from the repository root
pip install -e "ml[dev]"     # with pytest / ruff / mypy
```

Pinned runtime dependencies (build-contract section 14):

| Package | Version |
|---|---|
| scikit-learn | 1.6.0 |
| xgboost | 2.1.3 |
| pandas | 2.2.3 |
| numpy | 2.2.1 |
| joblib | 1.4.2 |

`GitPython` is deliberately **not** a dependency. `dataset.py` shells out to the `git`
binary instead, which keeps the ML package light enough to install into the API image
without dragging in the analyzer's dependency tree.

---

## Modules

| Module | Responsibility |
|---|---|
| `features.py` | `FEATURE_NAMES` (the normative feature order), `build_feature_frame`, `features_from_signals` — the backend bridge |
| `dataset.py` | `build_dataset_from_git` — walk history with `git log`, derive causal features, label with SZZ-lite |
| `train.py` | `train(df, out_dir)` — time-ordered split, XGBoost + `scale_pos_weight`, early stopping, probability calibration, persistence |
| `evaluate.py` | `evaluate(model, df)` — ROC-AUC, PR-AUC, Brier, precision/recall/F1, reliability table, gain importances; `format_report` |
| `predict.py` | `DefectPredictor` — graceful-degrading inference and per-feature explanations |
| `registry.py` | `MODEL_DIR`, `latest_model_path`, `save_model`, `list_models` |
| `cli.py` | `codelens-ml dataset \| train \| evaluate \| predict \| models` |

Importing `codelens_ml` itself is cheap — it pulls in pandas/numpy only, and resolves
`build_dataset_from_git`, `label_bug_inducing`, `TrainingReport` and `format_report`
lazily. The two heavy verbs are **not** re-exported from the package, because their names
collide with the submodules that define them; import them directly:

```python
from codelens_ml.train import train
from codelens_ml.evaluate import evaluate
```

---

## The feature contract

Seventeen features, **in this exact order** (build-contract section 11). Training and
inference both go through `build_feature_frame`, so the order can never drift:

```
lines_added, lines_removed, files_changed, symbols_changed,
max_complexity, avg_complexity, fan_in, fan_out, dependency_count,
churn_30d, churn_90d, author_count, test_ratio, blast_radius,
is_weekend, hour_of_day, entropy
```

`entropy` is the **Shannon entropy of the per-file change distribution** in bits:
`H = -Σ pᵢ log₂ pᵢ` where `pᵢ` is file *i*'s share of the changed lines. A 300-line change
in one file scores `0`; the same change spread evenly over 8 files scores `3`. Diffuse
changes are historically riskier than concentrated ones, so this is one of the strongest
cheap signals available.

Missing keys fall back to `FEATURE_DEFAULTS` (all `0.0`, except `author_count = 1.0`),
and non-finite values are replaced by the same defaults. Nothing in this package raises
on a partial or malformed feature dictionary.

### Backend bridge

`features_from_signals(signals: dict) -> dict` maps an `AnalysisSignals`-shaped **plain
dict** (from `dataclasses.asdict(...)` or straight out of `pr_analyses.signals` JSONB)
onto `FEATURE_NAMES`:

```python
from codelens_ml import DefectPredictor, features_from_signals

predictor = DefectPredictor.load()          # cache this
if predictor.available:
    probability = predictor.predict_one(features_from_signals(signals_dict))
```

`AnalysisSignals` is a PR-level view of the dependency graph and carries no raw graph
degrees, so three features are **documented approximations**:

| Feature | Source |
|---|---|
| `fan_in` | `max_fan_in`, falling back to `direct_dependents` |
| `fan_out` | `symbols_affected - symbols_changed` (impacted-but-unchanged symbols) |
| `dependency_count` | `direct_dependents + indirect_dependents` |
| `churn_30d` / `churn_90d` | both fall back to the aggregate `churn_score` |
| `entropy` | from `per_file_changes` when present, otherwise `log2(files_changed)` |

That last row is a genuine train/serve skew: the training set has real per-file
distributions, while inference falls back to the maximum-entropy assumption unless the
signals carry `per_file_changes`. Populating that key in `services/analysis/signals.py`
measurably improves the model — it is the single cheapest accuracy win available.

---

## Dataset — SZZ-lite

```bash
codelens-ml dataset --repo /srv/clones/acme-api --out data/acme.csv \
  --since-days 365 --max-commits 5000
```

Two `git log` passes are made; the repository is never checked out and **no repository
code is ever executed**:

1. `--numstat` — commit metadata + per-file added/deleted line counts.
2. `--patch --unified=0` (streamed) — hunk counts (`symbols_changed`), branch-keyword
   counts on added lines (`max_complexity` / `avg_complexity`) and import statements
   (`dependency_count`). Disable with `--no-patch-features` for a much faster,
   blunter dataset.

**Causal features.** Coupling, churn and author counts are accumulated while walking the
history *forward in time*, so a commit's features only ever see commits at or before it.
That is what makes the time-ordered split in `train.py` meaningful.

**Labelling.** Full SZZ blames every line removed by a fix commit; that needs a working
tree and a blame per hunk, which is far too slow for a 5 000-commit walk. The
approximation used here is *file + time-window overlap*: a commit `C` is labelled
`bug_introduced = 1` when a later commit `F` exists such that

* `F` lands within `label_window_days` (default 180) of `C`,
* `F`'s message matches `/fix|bug|hotfix|patch|revert|regression/i`,
* `F` and `C` modify at least one **source** file in common, and
* `F` is not `C`.

This over-approximates real SZZ (a fix touching a file does not prove it repaired *this*
commit's lines) and under-approximates it for bugs fixed later or elsewhere. It is a
reproducible **weak label** — treat the resulting probabilities as a ranking signal, not
ground truth.

**Right censoring.** Commits younger than the label window have not had time to be fixed,
so their `0` label is unreliable. They carry `is_censored = True` and are dropped by
default (`--keep-censored` to retain them).

Output columns: `FEATURE_NAMES + ["bug_introduced"] + ["commit_sha", "committed_at",
"author", "author_email", "subject", "is_fix", "is_censored", "paths"]`.

---

## Training

```bash
codelens-ml train --data data/acme.csv --out ml/models
codelens-ml train --repo /srv/clones/acme-api --out ml/models --save-dataset data/acme.csv
```

```python
from codelens_ml.train import train
report = train(df, "ml/models", test_size=0.2, random_state=42)
print(report.summary())
```

* **Time-ordered split when `committed_at` exists.** The last `test_size` fraction by
  commit time becomes the test set; the last 15 % of what remains becomes the validation
  slice. A random split leaks the future into the past — the causal features are
  cumulative and the SZZ label of an early commit is decided by *later* fix commits, so
  random K-fold produces optimistic AUCs that collapse in production. The chosen strategy
  is recorded in `metadata.json` as `split_strategy`.
* **Imbalance.** `scale_pos_weight = negatives / positives` on the training fold.
* **Early stopping** (`aucpr`, 50 rounds) on the validation slice.
* **Calibration.** `CalibratedClassifierCV` on the validation slice — isotonic with ≥ 200
  rows and ≥ 25 positives, Platt scaling otherwise. Boosted trees with
  `scale_pos_weight` produce badly shifted scores and the risk engine blends the output
  with deterministic `0..1` signals, so this step is mandatory. It degrades to `"none"`
  (with a recorded warning) rather than failing the run.
* **Operating threshold** is the best-F1 point on the validation slice and is stored in
  the metadata; `DefectPredictor.threshold` reads it back.

Artefacts: `out_dir/model.joblib` (a bundle of `{model, base_model, feature_names,
metadata}`) and `out_dir/metadata.json`.

---

## Evaluation

```bash
codelens-ml evaluate --data data/acme.csv --threshold 0.4
```

Reports ROC-AUC, PR-AUC, Brier score, log loss, precision / recall / F1 / confusion
matrix at the chosen threshold, a 10-bin reliability table, and the top-20 features by
XGBoost **gain**. `evaluate()` returns a JSON-serialisable dict; `format_report()`
renders it for the terminal. Metrics that are undefined for the data (ROC-AUC on a
single-class fold) come back as `None` instead of raising.

---

## Inference

```bash
codelens-ml predict --features '{"lines_added": 420, "files_changed": 9}' --explain
```

`DefectPredictor` **never raises**:

| Situation | Behaviour |
|---|---|
| No model on disk | `available is False`, `predict_one → None` |
| Corrupt `model.joblib` | `available is False`, reason in `.error` |
| `xgboost` not importable | explanations fall back to global importances |
| Malformed feature dict | coerced to defaults, still scored |

`explain(features)` returns `[(feature, contribution)]` sorted by magnitude, using the
booster's exact `pred_contribs` (TreeSHAP log-odds contributions) when an XGBoost model
is reachable, and global gain importances otherwise.

---

## Model registry

`MODEL_DIR` resolution order:

1. `$CODELENS_ML_MODEL_DIR`
2. `<package>/../models` (i.e. `ml/models` in a source checkout), when it exists
3. `./models`

Both a flat `<dir>/model.joblib` and a versioned `<dir>/<version>/model.joblib` layout
are supported; `latest_model_path()` picks the newest by `metadata.trained_at`, then by
file mtime.

```bash
codelens-ml models          # list what is on disk
```

---

## Tests

```bash
pytest ml/tests
```

The suite runs with **no trained model present and no network access** — it is the
regression test for the graceful-degradation contract, plus a tripwire on the
`FEATURE_NAMES` ordering.
