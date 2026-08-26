"""Build a labelled defect-prediction dataset from a Git repository.

Design notes
------------

* **No GitPython.** ``codelens_ml`` stays dependency-light (contract section 14 pins only
  scikit-learn / xgboost / pandas / numpy / joblib), so history is read by shelling out to
  ``git`` with machine-readable ``--pretty=format:`` records. The repository is never
  checked out and no repository code is executed — only ``git log`` is invoked.

* **Causal (leak-free) features.** Coupling, churn and author features are accumulated
  while walking the history *forward in time*. A commit's features therefore only ever
  see commits at or before it, which is what makes the time-ordered train/test split in
  :mod:`codelens_ml.train` meaningful.

* **SZZ-lite labelling.** See :func:`label_bug_inducing`.

Two ``git log`` passes are made:

1. ``--numstat`` — commit metadata plus per-file added/deleted line counts.
2. ``--patch --unified=0`` — streamed, used only to count hunks (a proxy for the number
   of changed symbols), branch keywords on added lines (a proxy for complexity) and
   import statements (a proxy for the dependency count).
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import time
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import fmean
from typing import Any

import pandas as pd

from codelens_ml.features import (
    FEATURE_NAMES,
    LABEL_COLUMN,
    build_feature_frame,
    shannon_entropy,
)

logger = logging.getLogger(__name__)

__all__ = [
    "DATASET_COLUMNS",
    "DEFAULT_LABEL_WINDOW_DAYS",
    "DEFAULT_MAX_COMMITS",
    "DEFAULT_SINCE_DAYS",
    "FIX_PATTERN",
    "METADATA_COLUMNS",
    "CommitRecord",
    "GitCommandError",
    "PatchStats",
    "build_dataset_from_git",
    "collect_commits",
    "is_test_path",
    "label_bug_inducing",
    "read_dataset",
    "write_dataset",
]

DEFAULT_SINCE_DAYS = 365
DEFAULT_MAX_COMMITS = 5000
DEFAULT_LABEL_WINDOW_DAYS = 180

#: Metadata columns appended to :data:`~codelens_ml.features.FEATURE_NAMES`.
METADATA_COLUMNS: list[str] = [
    "commit_sha",
    "committed_at",
    "author",
    "author_email",
    "subject",
    "is_fix",
    "is_censored",
    "paths",
]

#: Full column order of the frame returned by :func:`build_dataset_from_git`.
DATASET_COLUMNS: list[str] = [*FEATURE_NAMES, LABEL_COLUMN, *METADATA_COLUMNS]

#: Commit-message heuristic used by the SZZ-lite labeller.
FIX_PATTERN = re.compile(r"fix|bug|hotfix|patch|revert|regression", re.IGNORECASE)

_RECORD_SEP = "\x01"
_FIELD_SEP = "\x1f"
_BODY_SEP = "\x02"
_LOG_FORMAT = (
    f"{_RECORD_SEP}%H{_FIELD_SEP}%an{_FIELD_SEP}%ae{_FIELD_SEP}%aI"
    f"{_FIELD_SEP}%P{_FIELD_SEP}%s{_FIELD_SEP}%b{_BODY_SEP}"
)

_RENAME_BRACES = re.compile(r"\{([^{}]*) => ([^{}]*)\}")

_TEST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(^|/)tests?(/|$)", re.IGNORECASE),
    re.compile(r"(^|/)__tests__(/|$)", re.IGNORECASE),
    re.compile(r"(^|/)spec(/|$)", re.IGNORECASE),
    re.compile(r"(^|/)test_[^/]+$", re.IGNORECASE),
    re.compile(r"[^/]+_test\.[A-Za-z0-9]+$", re.IGNORECASE),
    re.compile(r"[^/]+\.(test|spec)\.[A-Za-z0-9]+$", re.IGNORECASE),
    re.compile(r"(^|/)conftest\.py$", re.IGNORECASE),
)

_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".ts",
        ".tsx",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".rb",
        ".php",
        ".cs",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".scala",
        ".swift",
        ".m",
        ".sql",
        ".sh",
    }
)

# Branch-introducing tokens counted on added lines; a cheap cyclomatic-complexity proxy.
_BRANCH_PATTERN = re.compile(
    r"\b(if|elif|else\s+if|for|while|case|catch|except|switch|finally)\b|&&|\|\||\?\?"
)

# Import-like statements counted on added lines; a cheap dependency-count proxy.
_IMPORT_PATTERN = re.compile(
    r"^\s*(?:from\s+[\w./@-]+\s+import\b"
    r"|import\s+[\w.{*]"
    r"|(?:const|let|var)\s+[^=]+=\s*require\s*\("
    r"|require\s*\("
    r"|export\s+(?:\*|\{[^}]*\})\s+from\b"
    r"|#include\b)"
)


class GitCommandError(RuntimeError):
    """Raised when a ``git`` subprocess fails or is unavailable."""


@dataclass(slots=True)
class PatchStats:
    """Cheap, patch-derived proxies collected during the streaming ``--patch`` pass."""

    hunks: int = 0
    import_lines: int = 0
    branch_hits: dict[str, int] = field(default_factory=dict)

    @property
    def max_complexity(self) -> float:
        """Highest per-file branch-token count in the commit."""
        return float(max(self.branch_hits.values(), default=0))

    @property
    def avg_complexity(self) -> float:
        """Mean per-file branch-token count in the commit."""
        if not self.branch_hits:
            return 0.0
        return float(fmean(self.branch_hits.values()))


@dataclass(slots=True)
class CommitRecord:
    """A single commit parsed out of ``git log --numstat``."""

    sha: str
    author: str
    author_email: str
    committed_at: datetime
    local_time: datetime
    parents: tuple[str, ...]
    subject: str
    body: str
    files: dict[str, tuple[int, int]]

    @property
    def additions(self) -> int:
        """Total added lines across all files of the commit."""
        return sum(added for added, _ in self.files.values())

    @property
    def deletions(self) -> int:
        """Total deleted lines across all files of the commit."""
        return sum(deleted for _, deleted in self.files.values())

    @property
    def is_fix(self) -> bool:
        """Whether the commit message looks like a bug fix / revert."""
        return bool(FIX_PATTERN.search(self.subject) or FIX_PATTERN.search(self.body))

    @property
    def code_files(self) -> list[str]:
        """Changed files whose extension looks like source code."""
        return [path for path in self.files if Path(path).suffix.lower() in _CODE_EXTENSIONS]

    @property
    def entropy(self) -> float:
        """Shannon entropy of the per-file change distribution (bits)."""
        return shannon_entropy(added + deleted for added, deleted in self.files.values())

    @property
    def test_ratio(self) -> float:
        """Fraction of the commit's files that are tests."""
        if not self.files:
            return 0.0
        tests = sum(1 for path in self.files if is_test_path(path))
        return tests / len(self.files)


def is_test_path(path: str) -> bool:
    """Return ``True`` when ``path`` looks like a test file."""
    normalised = path.replace("\\", "/")
    return any(pattern.search(normalised) for pattern in _TEST_PATTERNS)


# --------------------------------------------------------------------------------------
# git plumbing
# --------------------------------------------------------------------------------------


def _git_executable() -> str:
    executable = shutil.which("git")
    if executable is None:
        raise GitCommandError("`git` executable not found on PATH")
    return executable


def _base_args(repo_path: Path) -> list[str]:
    return [_git_executable(), "-C", str(repo_path), "--no-pager"]


def _validate_repo(repo_path: str | Path) -> Path:
    path = Path(repo_path).expanduser().resolve()
    if not path.is_dir():
        raise GitCommandError(f"not a directory: {path}")
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [*_base_args(path), "rev-parse", "--git-dir"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    if completed.returncode != 0:
        raise GitCommandError(f"{path} is not a git repository: {completed.stderr.strip()}")
    return path


def _run_git(repo_path: Path, args: Sequence[str], *, timeout: int) -> str:
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [*_base_args(repo_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise GitCommandError(
            f"git {' '.join(args)} failed ({completed.returncode}): {completed.stderr.strip()}"
        )
    return completed.stdout


def _stream_git(repo_path: Path, args: Sequence[str], *, timeout: int) -> Iterator[str]:
    """Yield stdout lines of a git command, killing it when ``timeout`` is exceeded."""
    process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [*_base_args(repo_path), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    deadline = time.monotonic() + timeout
    try:
        for line in process.stdout or ():
            if time.monotonic() > deadline:
                logger.warning("git %s exceeded %ss; truncating output", args[0], timeout)
                break
            yield line.rstrip("\n")
    finally:
        if process.stdout is not None:
            process.stdout.close()
        if process.poll() is None:
            process.kill()
        process.wait()


def _normalise_numstat_path(raw: str) -> str:
    """Resolve git's rename notation to the *new* path."""
    path = raw.strip()
    if "=>" in path:
        if "{" in path:
            path = _RENAME_BRACES.sub(lambda match: match.group(2), path)
            path = path.replace("//", "/")
        else:
            path = path.split("=>", 1)[1]
    return path.strip().strip('"')


def _parse_commit_chunk(chunk: str) -> CommitRecord | None:
    head, separator, tail = chunk.partition(_BODY_SEP)
    if not separator:
        return None
    fields = head.split(_FIELD_SEP)
    if len(fields) < 7:
        return None
    sha, author, email, iso_date, parents, subject, body = fields[:7]
    sha = sha.strip()
    if not sha:
        return None
    try:
        local_time = datetime.fromisoformat(iso_date.strip())
    except ValueError:
        return None
    if local_time.tzinfo is None:
        local_time = local_time.replace(tzinfo=UTC)

    files: dict[str, tuple[int, int]] = {}
    for line in tail.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split("\t")
        if len(parts) < 3:
            continue
        added_raw, deleted_raw, path_raw = parts[0], parts[1], "\t".join(parts[2:])
        added = 0 if added_raw == "-" else int(added_raw) if added_raw.isdigit() else 0
        deleted = 0 if deleted_raw == "-" else int(deleted_raw) if deleted_raw.isdigit() else 0
        path = _normalise_numstat_path(path_raw)
        if not path:
            continue
        previous = files.get(path, (0, 0))
        files[path] = (previous[0] + added, previous[1] + deleted)

    if not files:
        return None

    return CommitRecord(
        sha=sha,
        author=author.strip(),
        author_email=email.strip(),
        committed_at=local_time.astimezone(UTC),
        local_time=local_time,
        parents=tuple(part for part in parents.split() if part),
        subject=subject.strip(),
        body=body.strip(),
        files=files,
    )


def collect_commits(
    repo_path: str | Path,
    *,
    since_days: int = DEFAULT_SINCE_DAYS,
    max_commits: int = DEFAULT_MAX_COMMITS,
    timeout: int = 600,
) -> list[CommitRecord]:
    """Return the repository's commits in **chronological** (oldest-first) order.

    Merge commits are excluded: their numstat is relative to the first parent and would
    double-count work already attributed to the branch commits.
    """
    path = _validate_repo(repo_path)
    args = [
        "log",
        "--no-merges",
        "--numstat",
        "--no-color",
        f"--max-count={max(int(max_commits), 1)}",
        f"--pretty=format:{_LOG_FORMAT}",
    ]
    if since_days and since_days > 0:
        args.insert(1, f"--since={int(since_days)} days ago")

    stdout = _run_git(path, args, timeout=timeout)
    commits: list[CommitRecord] = []
    for chunk in stdout.split(_RECORD_SEP):
        if not chunk.strip():
            continue
        record = _parse_commit_chunk(chunk)
        if record is not None:
            commits.append(record)

    commits.sort(key=lambda commit: (commit.committed_at, commit.sha))
    return commits


def _collect_patch_stats(
    repo_path: Path,
    *,
    since_days: int,
    max_commits: int,
    timeout: int,
    max_lines: int,
) -> dict[str, PatchStats]:
    """Stream ``git log --patch --unified=0`` and derive per-commit patch proxies."""
    args = [
        "log",
        "--no-merges",
        "--patch",
        "--unified=0",
        "--no-color",
        "--no-textconv",
        f"--max-count={max(int(max_commits), 1)}",
        f"--pretty=format:{_RECORD_SEP}%H",
    ]
    if since_days and since_days > 0:
        args.insert(1, f"--since={int(since_days)} days ago")

    stats: dict[str, PatchStats] = {}
    current: PatchStats | None = None
    current_file: str | None = None
    seen_lines = 0

    try:
        for line in _stream_git(repo_path, args, timeout=timeout):
            seen_lines += 1
            if seen_lines > max_lines:
                logger.warning("patch pass truncated after %s lines", max_lines)
                break
            if line.startswith(_RECORD_SEP):
                sha = line[1:].strip()
                current = PatchStats()
                current_file = None
                if sha:
                    stats[sha] = current
                continue
            if current is None:
                continue
            if line.startswith("@@"):
                current.hunks += 1
                continue
            if line.startswith("+++ "):
                target = line[4:].strip()
                if target in {"/dev/null", ""}:
                    current_file = None
                else:
                    current_file = target[2:] if target.startswith("b/") else target
                continue
            if line.startswith(("--- ", "diff --git", "index ", "similarity index")):
                continue
            if line.startswith("+"):
                content = line[1:]
                if _IMPORT_PATTERN.match(content):
                    current.import_lines += 1
                hits = len(_BRANCH_PATTERN.findall(content))
                if hits and current_file is not None:
                    current.branch_hits[current_file] = (
                        current.branch_hits.get(current_file, 0) + hits
                    )
    except GitCommandError:
        logger.warning("patch pass unavailable; falling back to numstat-only features")
        return {}

    return stats


# --------------------------------------------------------------------------------------
# SZZ-lite labelling
# --------------------------------------------------------------------------------------


def label_bug_inducing(
    commits: Sequence[CommitRecord],
    *,
    window_days: int = DEFAULT_LABEL_WINDOW_DAYS,
) -> list[int]:
    """Label each commit as bug-inducing using an **SZZ-lite** heuristic.

    Full SZZ runs ``git blame`` on the lines removed by a fix commit and marks the
    commits that last touched those lines. That is accurate but requires a blame per
    fix hunk, which is far too slow for a 5 000-commit walk and needs a working tree.

    The approximation implemented here is *file + time-window overlap*:

    A commit ``C`` is labelled ``1`` when some later commit ``F`` exists such that

    * ``F.committed_at`` lies in ``(C.committed_at, C.committed_at + window_days]``,
    * ``F``'s subject or body matches ``/fix|bug|hotfix|patch|revert|regression/i``,
    * ``F`` and ``C`` modify at least one **source file** in common, and
    * ``F is not C``.

    This over-approximates real SZZ (a fix touching a file does not prove it repaired
    *this* commit's lines) and under-approximates it for bugs fixed outside the window
    or in a different file. It is a well-understood, reproducible weak label — treat the
    resulting probabilities as a ranking signal, not ground truth.

    Returns a list of ``0``/``1`` labels aligned with ``commits``.
    """
    window = timedelta(days=max(int(window_days), 1))

    fix_times: dict[str, list[datetime]] = defaultdict(list)
    fix_shas: dict[str, list[str]] = defaultdict(list)
    ordered = sorted(commits, key=lambda commit: (commit.committed_at, commit.sha))
    for commit in ordered:
        if not commit.is_fix:
            continue
        for path in commit.code_files:
            fix_times[path].append(commit.committed_at)
            fix_shas[path].append(commit.sha)

    labels: list[int] = []
    for commit in commits:
        upper = commit.committed_at + window
        label = 0
        for path in commit.code_files:
            times = fix_times.get(path)
            if not times:
                continue
            shas = fix_shas[path]
            index = bisect_right(times, commit.committed_at)
            while index < len(times) and times[index] <= upper:
                if shas[index] != commit.sha:
                    label = 1
                    break
                index += 1
            if label:
                break
        labels.append(label)
    return labels


# --------------------------------------------------------------------------------------
# Dataset assembly
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class _HistoryState:
    """Causal accumulators updated while walking the history forward in time."""

    cochange: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    file_authors: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    file_times: dict[str, list[datetime]] = field(default_factory=lambda: defaultdict(list))
    file_shas: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    def churn(self, paths: Iterable[str], now: datetime, days: int) -> int:
        """Number of distinct earlier commits touching ``paths`` in the last ``days``."""
        cutoff = now - timedelta(days=days)
        seen: set[str] = set()
        for path in paths:
            times = self.file_times.get(path)
            if not times:
                continue
            shas = self.file_shas[path]
            start = bisect_right(times, cutoff)
            for index in range(start, len(times)):
                if times[index] < now:
                    seen.add(shas[index])
        return len(seen)

    def update(self, commit: CommitRecord, *, max_files_per_commit: int) -> None:
        """Fold ``commit`` into the accumulators."""
        paths = list(commit.files)
        if len(paths) <= max_files_per_commit:
            for path in paths:
                neighbours = self.cochange[path]
                for other in paths:
                    if other != path:
                        neighbours.add(other)
        for path in paths:
            self.file_authors[path].add(commit.author_email or commit.author)
            self.file_times[path].append(commit.committed_at)
            self.file_shas[path].append(commit.sha)


def _record_for(
    commit: CommitRecord,
    state: _HistoryState,
    patch: PatchStats | None,
) -> dict[str, Any]:
    """Build the raw feature record for one commit from causal history + patch stats."""
    paths = list(commit.files)
    degrees = [len(state.cochange.get(path, ())) for path in paths]
    coupled: set[str] = set()
    for path in paths:
        coupled |= state.cochange.get(path, set())
    coupled -= set(paths)

    authors: set[str] = {commit.author_email or commit.author}
    for path in paths:
        authors |= state.file_authors.get(path, set())

    hunks = patch.hunks if patch is not None else 0
    symbols_changed = float(hunks) if hunks else float(len(paths))

    dependency_count = float(patch.import_lines) if patch is not None else 0.0
    if dependency_count == 0.0:
        dependency_count = float(len(commit.code_files))

    return {
        "lines_added": float(commit.additions),
        "lines_removed": float(commit.deletions),
        "files_changed": float(len(paths)),
        "symbols_changed": symbols_changed,
        "max_complexity": patch.max_complexity if patch is not None else 0.0,
        "avg_complexity": patch.avg_complexity if patch is not None else 0.0,
        "fan_in": float(max(degrees, default=0)),
        "fan_out": float(fmean(degrees)) if degrees else 0.0,
        "dependency_count": dependency_count,
        "churn_30d": float(state.churn(paths, commit.committed_at, 30)),
        "churn_90d": float(state.churn(paths, commit.committed_at, 90)),
        "author_count": float(len(authors)),
        "test_ratio": commit.test_ratio,
        "blast_radius": float(len(coupled)),
        "is_weekend": 1.0 if commit.local_time.weekday() >= 5 else 0.0,
        "hour_of_day": float(commit.local_time.hour),
        "entropy": commit.entropy,
    }


def build_dataset_from_git(
    repo_path: str | Path,
    since_days: int = DEFAULT_SINCE_DAYS,
    max_commits: int = DEFAULT_MAX_COMMITS,
    *,
    label_window_days: int = DEFAULT_LABEL_WINDOW_DAYS,
    include_patch_features: bool = True,
    drop_censored: bool = True,
    max_files_per_commit: int = 50,
    timeout: int = 900,
    max_patch_lines: int = 2_000_000,
) -> pd.DataFrame:
    """Walk a repository's history and return a labelled training frame.

    Parameters
    ----------
    repo_path:
        Path to a local clone. Only ``git log`` is invoked; nothing is checked out and no
        repository code is ever executed.
    since_days:
        Only consider commits newer than this. ``0`` or negative means "all history".
    max_commits:
        Hard cap on the number of commits walked (newest first, then re-sorted
        chronologically).
    label_window_days:
        Look-ahead window for the SZZ-lite labeller (see :func:`label_bug_inducing`).
    include_patch_features:
        Run the second, streaming ``--patch`` pass that yields ``symbols_changed``,
        ``max_complexity``, ``avg_complexity`` and ``dependency_count``. Disable it for a
        much faster (but blunter) dataset.
    drop_censored:
        Commits younger than ``label_window_days`` have not had time to be "fixed" yet,
        so their ``0`` label is unreliable (right censoring). They are dropped by default;
        set ``False`` to keep them and filter on the ``is_censored`` column yourself.
    max_files_per_commit:
        Commits touching more files than this do not contribute co-change edges. An
        initial import, a repo-wide reformat or a vendored-dependency dump would
        otherwise create a near-complete co-change graph and saturate ``fan_in`` /
        ``fan_out`` / ``blast_radius`` for every later commit.

    Returns
    -------
    pandas.DataFrame
        Columns :data:`DATASET_COLUMNS` — the ordered
        :data:`~codelens_ml.features.FEATURE_NAMES`, the ``bug_introduced`` label, and the
        metadata columns needed for the time-ordered split and for auditing.
    """
    path = _validate_repo(repo_path)
    commits = collect_commits(path, since_days=since_days, max_commits=max_commits, timeout=timeout)
    if not commits:
        logger.warning("no commits found in %s for the requested window", path)
        return pd.DataFrame(columns=DATASET_COLUMNS)

    patch_stats: dict[str, PatchStats] = {}
    if include_patch_features:
        patch_stats = _collect_patch_stats(
            path,
            since_days=since_days,
            max_commits=max_commits,
            timeout=timeout,
            max_lines=max_patch_lines,
        )

    state = _HistoryState()
    records: list[dict[str, Any]] = []
    for commit in commits:
        records.append(_record_for(commit, state, patch_stats.get(commit.sha)))
        state.update(commit, max_files_per_commit=max_files_per_commit)

    labels = label_bug_inducing(commits, window_days=label_window_days)

    frame = build_feature_frame(records)
    frame[LABEL_COLUMN] = pd.Series(labels, dtype="int64")

    horizon = commits[-1].committed_at - timedelta(days=max(int(label_window_days), 1))
    frame["commit_sha"] = [commit.sha for commit in commits]
    frame["committed_at"] = pd.to_datetime([commit.committed_at for commit in commits], utc=True)
    frame["author"] = [commit.author for commit in commits]
    frame["author_email"] = [commit.author_email for commit in commits]
    frame["subject"] = [commit.subject[:200] for commit in commits]
    frame["is_fix"] = [bool(commit.is_fix) for commit in commits]
    frame["is_censored"] = [commit.committed_at > horizon for commit in commits]
    frame["paths"] = [";".join(list(commit.files)[:20]) for commit in commits]

    if drop_censored:
        keep = ~frame["is_censored"].to_numpy()
        frame = frame.loc[keep].reset_index(drop=True)

    frame = frame[DATASET_COLUMNS]
    logger.info(
        "built dataset: %s rows, %s positives (%.2f%%)",
        len(frame),
        int(frame[LABEL_COLUMN].sum()) if len(frame) else 0,
        100.0 * float(frame[LABEL_COLUMN].mean()) if len(frame) else 0.0,
    )
    return frame


def write_dataset(frame: pd.DataFrame, path: str | Path) -> Path:
    """Write ``frame`` to ``path`` as CSV (the only format ml's pinned deps support)."""
    target = Path(path).expanduser()
    if target.parent and not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    if target.suffix.lower() not in {".csv", ""}:
        logger.warning("writing CSV content to %s (only CSV is supported)", target)
    frame.to_csv(target, index=False)
    return target


def read_dataset(path: str | Path) -> pd.DataFrame:
    """Read a dataset CSV written by :func:`write_dataset`, parsing ``committed_at``."""
    frame = pd.read_csv(Path(path).expanduser())
    if "committed_at" in frame.columns:
        frame["committed_at"] = pd.to_datetime(
            frame["committed_at"], utc=True, errors="coerce", format="mixed"
        )
    return frame
