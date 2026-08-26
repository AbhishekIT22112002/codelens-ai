"""Command-line entry point for the CodeLens ML package.

Examples
--------

::

    codelens-ml dataset  --repo /srv/clones/acme-api --out data/acme.csv
    codelens-ml train    --data data/acme.csv --out ml/models
    codelens-ml train    --repo /srv/clones/acme-api --out ml/models
    codelens-ml evaluate --data data/acme.csv --threshold 0.4
    codelens-ml predict  --features '{"lines_added": 420, "files_changed": 9}' --explain

The same commands are reachable as ``python -m codelens_ml.cli <subcommand>``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from codelens_ml import registry
from codelens_ml.dataset import (
    DEFAULT_LABEL_WINDOW_DAYS,
    DEFAULT_MAX_COMMITS,
    DEFAULT_SINCE_DAYS,
    build_dataset_from_git,
    read_dataset,
    write_dataset,
)
from codelens_ml.features import FEATURE_NAMES, LABEL_COLUMN

__all__ = ["build_parser", "main"]

_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=_LOG_FORMAT,
        stream=sys.stderr,
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser with all four subcommands."""
    parser = argparse.ArgumentParser(
        prog="codelens-ml",
        description="Dataset construction, training, evaluation and inference for the "
        "CodeLens AI defect-prediction model.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    subparsers = parser.add_subparsers(dest="command", required=True)

    dataset = subparsers.add_parser(
        "dataset", help="build a labelled dataset from a git repository"
    )
    dataset.add_argument("--repo", required=True, help="path to a local git clone")
    dataset.add_argument("--out", required=True, help="output CSV path")
    dataset.add_argument("--since-days", type=int, default=DEFAULT_SINCE_DAYS)
    dataset.add_argument("--max-commits", type=int, default=DEFAULT_MAX_COMMITS)
    dataset.add_argument("--label-window-days", type=int, default=DEFAULT_LABEL_WINDOW_DAYS)
    dataset.add_argument(
        "--keep-censored",
        action="store_true",
        help="keep commits younger than the label window (their 0 label is unreliable)",
    )
    dataset.add_argument(
        "--no-patch-features",
        action="store_true",
        help="skip the streaming --patch pass (faster, but blunter features)",
    )
    dataset.set_defaults(handler=_cmd_dataset)

    train_parser = subparsers.add_parser("train", help="train and persist a model")
    source = train_parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--data", help="dataset CSV produced by `codelens-ml dataset`")
    source.add_argument("--repo", help="build the dataset from this git clone first")
    train_parser.add_argument(
        "--out", default=None, help="output directory (default: the resolved model dir)"
    )
    train_parser.add_argument("--test-size", type=float, default=0.2)
    train_parser.add_argument("--random-state", type=int, default=42)
    train_parser.add_argument("--since-days", type=int, default=DEFAULT_SINCE_DAYS)
    train_parser.add_argument("--max-commits", type=int, default=DEFAULT_MAX_COMMITS)
    train_parser.add_argument("--label-window-days", type=int, default=DEFAULT_LABEL_WINDOW_DAYS)
    train_parser.add_argument(
        "--keep-censored",
        action="store_true",
        help="keep commits younger than the label window (--repo mode only)",
    )
    train_parser.add_argument(
        "--save-dataset", default=None, help="also write the built dataset to this CSV"
    )
    train_parser.add_argument("--json", action="store_true", help="emit the report as JSON")
    train_parser.set_defaults(handler=_cmd_train)

    evaluate_parser = subparsers.add_parser("evaluate", help="score a model on a dataset")
    evaluate_parser.add_argument("--data", required=True, help="dataset CSV")
    evaluate_parser.add_argument(
        "--model", default=None, help="model.joblib or its directory (default: latest)"
    )
    evaluate_parser.add_argument("--threshold", type=float, default=None)
    evaluate_parser.add_argument("--bins", type=int, default=10)
    evaluate_parser.add_argument("--json", action="store_true", help="emit JSON")
    evaluate_parser.set_defaults(handler=_cmd_evaluate)

    predict_parser = subparsers.add_parser("predict", help="score one feature dictionary")
    predict_parser.add_argument(
        "--features",
        default=None,
        help='JSON object of features, or "-" to read JSON from stdin',
    )
    predict_parser.add_argument("--features-file", default=None, help="path to a JSON file")
    predict_parser.add_argument("--model", default=None, help="model.joblib or its directory")
    predict_parser.add_argument("--explain", action="store_true")
    predict_parser.add_argument("--top-n", type=int, default=10)
    predict_parser.set_defaults(handler=_cmd_predict)

    models_parser = subparsers.add_parser("models", help="list models found on disk")
    models_parser.add_argument("--dir", default=None, help="model directory to scan")
    models_parser.set_defaults(handler=_cmd_models)

    return parser


# --------------------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------------------


def _cmd_dataset(args: argparse.Namespace) -> int:
    frame = build_dataset_from_git(
        args.repo,
        since_days=args.since_days,
        max_commits=args.max_commits,
        label_window_days=args.label_window_days,
        include_patch_features=not args.no_patch_features,
        drop_censored=not args.keep_censored,
    )
    if frame.empty:
        print(
            "no rows produced. Either no commits matched --since-days, or the history is "
            f"shorter than the {args.label_window_days}-day label window and every commit "
            "was censored - lower --label-window-days or pass --keep-censored.",
            file=sys.stderr,
        )
        return 1
    path = write_dataset(frame, args.out)
    positives = int(frame[LABEL_COLUMN].sum())
    print(f"rows        {len(frame)}")
    print(f"positives   {positives} ({positives / len(frame):.2%})")
    print(f"features    {len(FEATURE_NAMES)}")
    print(f"written     {path}")
    return 0


def _load_training_frame(args: argparse.Namespace) -> Any:
    if args.data:
        return read_dataset(args.data)
    frame = build_dataset_from_git(
        args.repo,
        since_days=args.since_days,
        max_commits=args.max_commits,
        label_window_days=args.label_window_days,
        drop_censored=not args.keep_censored,
    )
    if args.save_dataset:
        write_dataset(frame, args.save_dataset)
    return frame


def _cmd_train(args: argparse.Namespace) -> int:
    from codelens_ml.train import train

    frame = _load_training_frame(args)
    if frame.empty:
        print(
            "dataset is empty; nothing to train on. If the repository history is shorter "
            f"than the {args.label_window_days}-day label window every commit is censored "
            "- lower --label-window-days or pass --keep-censored.",
            file=sys.stderr,
        )
        return 1
    out_dir = Path(args.out) if args.out else registry.resolve_model_dir()
    report = train(
        frame,
        out_dir,
        test_size=args.test_size,
        random_state=args.random_state,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, default=str))
    else:
        print(report.summary())
    return 0


def _resolve_model(path: str | None) -> tuple[Any, Any, list[str], Any]:
    bundle, resolved = registry.load_bundle(path)
    return bundle["model"], bundle.get("base_model"), bundle["feature_names"], resolved


def _cmd_evaluate(args: argparse.Namespace) -> int:
    from codelens_ml.evaluate import evaluate, format_report

    frame = read_dataset(args.data)
    if frame.empty:
        print("dataset is empty", file=sys.stderr)
        return 1
    try:
        model, base_model, feature_names, resolved = _resolve_model(args.model)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    metadata = registry.load_metadata(Path(resolved).parent)
    threshold = args.threshold
    if threshold is None:
        threshold = float(metadata.get("threshold", 0.5))

    report = evaluate(
        model,
        frame,
        threshold=threshold,
        n_bins=args.bins,
        feature_names=feature_names,
        base_model=base_model,
    )
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(f"model: {resolved}")
        print(format_report(report))
    return 0


def _read_features(args: argparse.Namespace) -> dict[str, Any]:
    if args.features_file:
        raw = Path(args.features_file).read_text(encoding="utf-8")
    elif args.features in {None, "-"}:
        raw = sys.stdin.read()
    else:
        raw = args.features
    if not raw.strip():
        raise ValueError("no features supplied (use --features, --features-file or stdin)")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"features are not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("features must be a JSON object")
    return payload


def _cmd_predict(args: argparse.Namespace) -> int:
    from codelens_ml.predict import DefectPredictor

    try:
        features = _read_features(args)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2

    predictor = DefectPredictor.load(args.model)
    if not predictor.available:
        print(
            json.dumps(
                {
                    "available": False,
                    "defect_probability": None,
                    "reason": predictor.error,
                },
                indent=2,
            )
        )
        return 3

    probability = predictor.predict_one(features)
    payload: dict[str, Any] = {
        "available": True,
        "version": predictor.version,
        "threshold": predictor.threshold,
        "defect_probability": probability,
    }
    if args.explain:
        payload["contributions"] = [
            {"feature": name, "contribution": value}
            for name, value in predictor.explain(features, top_n=args.top_n)
        ]
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_models(args: argparse.Namespace) -> int:
    entries = registry.list_models(args.dir)
    directory = Path(args.dir) if args.dir else registry.resolve_model_dir()
    if not entries:
        print(f"no models found under {directory}")
        return 1
    print(f"{'version':<18} {'trained_at':<28} path")
    for entry in entries:
        print(f"{entry.version or '-':<18} {entry.trained_at or '-':<28} {entry.model_path}")
    return 0


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    """Parse ``argv`` and dispatch to the selected subcommand. Returns the exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    _configure_logging(bool(getattr(args, "verbose", False)))
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - top-level CLI guard: every failure
        # becomes a message plus exit code 1 rather than a traceback. The traceback is
        # still available at debug level.
        logging.getLogger(__name__).debug("command failed", exc_info=True)
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
