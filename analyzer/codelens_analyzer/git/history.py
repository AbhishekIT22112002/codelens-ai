from __future__ import annotations

# Git history mining: what the *past* says about the risk of a change.
#
# Static analysis tells us how a file is shaped; history tells us how it behaves. A
# function with a cyclomatic complexity of 4 that thirteen people have rewritten eleven
# times this quarter is a far worse bet than a complexity-20 parser nobody has touched in
# two years, and no AST can see that. Everything the risk engine calls "historical churn",
# every hotspot ranking and every defect-prediction feature vector is produced here.
#
# Design rules
# ------------
# 1. **One pass, not one call per file.** `file_churn`, `co_change` and `defect_density`
#    each shell out exactly once, to a single `git log --numstat`, and fold the stream in
#    memory. A per-file `git log` loop is O(files) processes and is what makes naive
#    implementations of this unusable on a real repository.
# 2. **The parse cannot be corrupted by commit content.** Commit messages contain
#    newlines, tabs, `-- ` lines and, occasionally, whole diffs. Every invocation therefore
#    uses `repo.COMMIT_FORMAT`, whose fields are separated by `\x1f`, whose records start
#    with `\x1e` and whose message is terminated by `\x1d` — three bytes git will never
#    emit inside a field. Paths come from `--numstat -z`, so a path containing a tab or a
#    quote cannot shift a column either. This is a real bug class, not a hypothetical:
#    line-oriented `git log` parsers silently attribute one commit's churn to another.
# 3. **Everything is bounded.** Every entry point takes `since_days` and `max_commits`,
#    passes a timeout to git, and caps the combinatorics (`max_files_per_commit`,
#    `max_pairs`) so a repository-wide sweep commit can never explode the pair table.
# 4. **A shallow clone yields empty results, never an exception.** History functions on a
#    truncated history would silently return numbers that are wrong rather than small
#    (the boundary commit looks like it created every file in the tree), so each entry
#    point checks `repo.is_shallow`, logs a warning and returns an empty result. Call
#    `GitRepo.unshallow()` first when real history is required.
# 5. **No repository code is ever executed.** Only `git log`/`git show`/`git rev-list`
#    reads, all of them through `GitRepo.run`, which prepends `repo.SAFETY_CONFIG`
#    (`core.hooksPath=/dev/null`, no credential helpers, no external diff drivers, ...)
#    and scrubs tokens out of every log line.
import logging
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import combinations
from typing import Any

from ..languages import is_test_path
from .repo import (
    COMMIT_FORMAT,
    CommitMeta,
    GitError,
    GitRepo,
    _parse_commit_record,
    unquote_git_path,
)

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_HISTORY_TIMEOUT",
    "FIX_SUBJECT_PATTERN",
    "MAX_FILES_PER_COMMIT",
    "MAX_PAIRS",
    "AuthorStats",
    "ChurnStats",
    "CoChangePair",
    "author_stats",
    "co_change",
    "commit_features",
    "defect_density",
    "file_churn",
    "recent_fix_commits",
    "shannon_entropy",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Default timeout (seconds) for one history-walking git command. Generous, because a
#: ``--numstat`` walk over several thousand commits of a large repository is genuinely
#: slow the first time (cold pack cache) and cheap afterwards.
DEFAULT_HISTORY_TIMEOUT = 180

#: Commits touching more than this many files are ignored by :func:`co_change`. A
#: repository-wide reformat, a vendored-dependency dump or a generated-client refresh
#: couples every file to every other file: 2 000 files would produce ~2 million pairs of
#: pure noise. Real logical coupling shows up in small, focused commits.
MAX_FILES_PER_COMMIT = 50

#: Hard cap on the number of distinct pairs :func:`co_change` will track. Once reached,
#: existing pairs keep accumulating support but no new pair is admitted, so memory stays
#: bounded on a pathological history.
MAX_PAIRS = 200_000

#: Subject lines that look like a bug fix, a revert or a regression.
#:
#: The build brief specifies ``\b(fix|bug|hotfix|patch|revert|regression|broken)\b``; this
#: pattern is a strict superset of it, adding the common inflections (``fixes``, ``fixed``,
#: ``reverted``, ...) because ``\bfix\b`` alone misses "Fixes #123", which is how most of
#: GitHub writes a fix commit. Word boundaries are kept, so ``patchwork`` and ``debugging``
#: still do not match.
FIX_SUBJECT_PATTERN = re.compile(
    r"\b(?:fix|fixes|fixed|fixing|fixup|bug|bugs|bugfix|hotfix|patch|patches"
    r"|revert|reverts|reverted|regression|regressions|broken)\b",
    re.IGNORECASE,
)

#: Record and group separators of :data:`~codelens_analyzer.git.repo.COMMIT_FORMAT`: every
#: commit record starts with ``_RECORD`` and its message is terminated by ``_GROUP``, after
#: which the numstat block begins. Splitting the field payload on ``\x1f`` is left to
#: ``repo._parse_commit_record`` so the two modules cannot drift apart.
_RECORD = "\x1e"
_GROUP = "\x1d"

#: ``{old => new}`` rename compaction produced by ``--numstat`` *without* ``-z``.
_RENAME_BRACES = re.compile(r"\{([^{}]*) => ([^{}]*)\}")

#: Uncompacted ``old => new`` rename form.
_RENAME_ARROW = " => "

#: Windows/POSIX command-line safety valve for the ``-- <pathspec>`` list appended to a
#: ``git log`` invocation.
_MAX_PATHSPECS = 100

#: Feature keys :func:`commit_features` cannot fill from git alone; they need the parsed
#: dependency graph, so the indexer overwrites them. Emitted as ``0.0`` so the returned
#: mapping always has the full ``codelens_ml.features.FEATURE_NAMES`` shape.
_GRAPH_DERIVED_FEATURES: tuple[str, ...] = (
    "symbols_changed",
    "max_complexity",
    "avg_complexity",
    "fan_in",
    "fan_out",
    "dependency_count",
    "blast_radius",
)


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ChurnStats:
    """How much one file changed inside a time window.

    ``first_seen`` and ``last_modified`` are the oldest and newest *authored* timestamps
    observed **inside the window**, not the file's true creation date: with
    ``since_days=90`` a five-year-old file that changed yesterday reports a ``first_seen``
    of at most 90 days ago.

    ``authors`` holds one identity per contributor — the commit's author e-mail when it has
    one, otherwise the author name — matching :class:`AuthorStats` so the two can be joined.
    """

    commits: int = 0
    insertions: int = 0
    deletions: int = 0
    authors: set[str] = field(default_factory=set)
    last_modified: datetime | None = None
    first_seen: datetime | None = None

    @property
    def changed_lines(self) -> int:
        """Total churn in lines (``insertions + deletions``).

        Deliberately *not* called ``churn``: ``metrics.hotspots`` probes its churn inputs
        for a ``churn``/``commit_count``/``commits`` attribute, and it wants a **commit**
        count. Feeding it a line count there would silently distort every hotspot score.
        """
        return self.insertions + self.deletions

    @property
    def author_count(self) -> int:
        """Number of distinct contributors in the window (``file_metrics.author_count``)."""
        return len(self.authors)

    @property
    def active_days(self) -> float:
        """Days between the first and last observed change (``0.0`` when only one)."""
        if self.first_seen is None or self.last_modified is None:
            return 0.0
        return max(0.0, (self.last_modified - self.first_seen).total_seconds() / 86400.0)


@dataclass(slots=True)
class CoChangePair:
    """Two files that keep changing together — logical coupling the AST cannot see.

    Association-rule terms, over the ``N`` commits considered (see :func:`co_change`):

    * ``together`` — raw number of commits that touched both files.
    * ``support`` — ``together / N``, the fraction of history containing the pair.
    * ``confidence`` — the *weaker* of the two directional confidences,
      ``together / max(count_a, count_b)``. Symmetric, so it does not depend on which path
      sorted first, and conservative: a pair only scores high when *both* files rarely
      change without the other.
    * ``lift`` — ``(together * N) / (count_a * count_b)``. ``1.0`` means the two files
      co-change exactly as often as chance would predict; ``> 1.0`` is real coupling.

    ``path_a < path_b`` always holds, so results are stable across runs.
    """

    path_a: str
    path_b: str
    together: int = 0
    support: float = 0.0
    confidence: float = 0.0
    lift: float = 0.0


@dataclass(slots=True)
class AuthorStats:
    """Ownership of a repository or of a single path.

    ``authors`` is ordered by descending commit count then identity, so ``authors[0]`` and
    :attr:`top_author` agree. Identities are the author e-mail (lowercased) when present,
    otherwise the author name.
    """

    authors: list[str] = field(default_factory=list)
    top_author: str | None = None
    bus_factor: int = 0
    ownership: dict[str, float] = field(default_factory=dict)
    commits: int = 0

    @property
    def author_count(self) -> int:
        """Number of distinct contributors."""
        return len(self.authors)


@dataclass(slots=True)
class _FileChange:
    """One ``--numstat`` entry: the per-file part of a commit."""

    path: str
    insertions: int = 0
    deletions: int = 0
    old_path: str | None = None
    is_binary: bool = False


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def shannon_entropy(counts: Iterable[float]) -> float:
    """Return the Shannon entropy (in bits) of a distribution given as raw counts.

    ``H = -sum(p_i * log2(p_i))`` over the normalised, strictly positive counts. A change
    concentrated in a single file scores ``0.0``; a change spread evenly over ``n`` files
    scores ``log2(n)``. Empty or degenerate input returns ``0.0``.

    Duplicated (rather than imported) from ``codelens_ml.features.shannon_entropy``: the
    analyzer is standalone and must not depend on the ML package, but the two definitions
    must stay numerically identical or a model trained on one would be scored with the
    other.
    """
    weights = [float(count) for count in counts if count and float(count) > 0]
    total = math.fsum(weights)
    if total <= 0 or len(weights) < 2:
        return 0.0
    entropy = 0.0
    for weight in weights:
        probability = weight / total
        if probability > 0:
            entropy -= probability * math.log2(probability)
    return max(entropy, 0.0)


def _clean_path(text: str) -> str:
    """Unquote and normalise a path emitted by git into a repo-relative POSIX path."""
    value = unquote_git_path(text.strip())
    value = value.replace("\\", "/").strip()
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _split_rename_path(text: str) -> tuple[str | None, str]:
    """Split a ``--numstat`` path that encodes a rename into ``(old_path, new_path)``.

    Handles both textual forms git uses when ``-z`` is *not* in play::

        pkg/{one.py => two.py}      -> ("pkg/one.py", "pkg/two.py")
        {src => lib}/util.ts        -> ("src/util.ts", "lib/util.ts")
        old.py => new.py            -> ("old.py", "new.py")
        pkg/plain.py                -> (None, "pkg/plain.py")

    A path with no rename marker is returned unchanged as the new path, so this is safe to
    call on every entry.
    """
    raw = text.strip()
    match = _RENAME_BRACES.search(raw)
    if match is not None:
        # Every group is expanded, not just the first: git only ever compacts one segment,
        # but a hand-built or future multi-group form must not leak `{a => b}` into a path.
        old = _RENAME_BRACES.sub(lambda m: m.group(1), raw)
        new = _RENAME_BRACES.sub(lambda m: m.group(2), raw)
        # `{ => sub}/f` collapses to `//f`; normalising kills the empty segment.
        return _clean_path(old.replace("//", "/")), _clean_path(new.replace("//", "/"))
    if _RENAME_ARROW in raw:
        old_text, _, new_text = raw.partition(_RENAME_ARROW)
        old_clean = _clean_path(old_text)
        new_clean = _clean_path(new_text)
        if new_clean:
            return (old_clean or None), new_clean
    return None, _clean_path(raw)


def _numstat_count(text: str) -> tuple[int, bool]:
    """Parse one ``--numstat`` count, mapping the binary marker ``-`` to ``(0, True)``."""
    value = text.strip()
    if value == "-":
        return 0, True
    try:
        return int(value), False
    except ValueError:
        return 0, False


def _parse_numstat_nul(tail: str) -> list[_FileChange]:
    """Parse the ``--numstat -z`` payload of one commit.

    Two token shapes are interleaved in the NUL-separated stream::

        "<add>\\t<del>\\t<path>"             a plain change
        "<add>\\t<del>\\t" , "<old>", "<new>"  a rename or copy (three tokens)
    """
    tokens = tail.split("\0")
    total = len(tokens)
    changes: list[_FileChange] = []
    index = 0
    while index < total:
        # git separates the pretty-format output from the diff with a newline, which lands
        # at the front of the first numstat token.
        token = tokens[index].lstrip("\r\n")
        index += 1
        if not token:
            continue
        fields = token.split("\t")
        if len(fields) < 3:
            continue
        insertions, binary_a = _numstat_count(fields[0])
        deletions, binary_b = _numstat_count(fields[1])
        inline = "\t".join(fields[2:])
        old_path: str | None = None
        if inline.strip() == "":
            old_path = _clean_path(tokens[index]) if index < total else None
            new_path = _clean_path(tokens[index + 1]) if index + 1 < total else ""
            index += 2
        else:
            old_path, new_path = _split_rename_path(inline)
        if not new_path:
            continue
        changes.append(
            _FileChange(
                path=new_path,
                insertions=insertions,
                deletions=deletions,
                old_path=old_path or None,
                is_binary=binary_a or binary_b,
            )
        )
    return changes


def _parse_numstat_lines(tail: str) -> list[_FileChange]:
    """Parse a line-oriented ``--numstat`` payload (no ``-z``), including ``{a => b}``."""
    changes: list[_FileChange] = []
    for line in tail.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) < 3:
            continue
        insertions, binary_a = _numstat_count(fields[0])
        deletions, binary_b = _numstat_count(fields[1])
        old_path, new_path = _split_rename_path("\t".join(fields[2:]))
        if not new_path:
            continue
        changes.append(
            _FileChange(
                path=new_path,
                insertions=insertions,
                deletions=deletions,
                old_path=old_path,
                is_binary=binary_a or binary_b,
            )
        )
    return changes


def _parse_numstat(tail: str) -> list[_FileChange]:
    """Parse the diff payload of one commit record, in either numstat encoding."""
    if not tail.strip("\r\n \t"):
        return []
    if "\0" in tail:
        return _parse_numstat_nul(tail)
    return _parse_numstat_lines(tail)


def _identity(meta: CommitMeta) -> str:
    """Stable author identity: the e-mail when present, else the name."""
    email = (meta.author_email or "").strip().lower()
    if email:
        return email
    return (meta.author_name or "").strip() or "unknown"


def _timestamp(meta: CommitMeta) -> datetime | None:
    """Best available timestamp for a commit (author date, then committer date)."""
    return meta.authored_at or meta.committed_at


class _PathAliases:
    """Follows files through renames while walking history newest-first.

    ``git log`` is reverse-chronological, so a rename is seen *before* the older commits
    that still used the old name. Recording ``old -> current`` as each rename goes by lets
    every later (older) mention be folded into the file's present-day path, which is the
    only key the API and the frontend can look up.
    """

    __slots__ = ("_aliases",)

    def __init__(self) -> None:
        self._aliases: dict[str, str] = {}

    def canonical(self, path: str) -> str:
        """Return the current name of ``path``."""
        return self._aliases.get(path, path)

    def record(self, change: _FileChange) -> str:
        """Register ``change``'s rename (if any) and return its canonical path."""
        target = self.canonical(change.path)
        if change.old_path and change.old_path != change.path:
            self._aliases[change.old_path] = target
        return target


# ---------------------------------------------------------------------------
# The single git-log channel
# ---------------------------------------------------------------------------


def _since_arg(since_days: int) -> list[str]:
    """Return the ``--since`` argument list (empty when ``since_days <= 0``)."""
    if since_days <= 0:
        return []
    cutoff = datetime.now(tz=UTC) - timedelta(days=int(since_days))
    return [f"--since={cutoff.isoformat()}"]


def _pathspec_args(paths: Sequence[str] | None) -> list[str]:
    """Return the ``-- <pathspec>...`` tail, capped at :data:`_MAX_PATHSPECS` entries."""
    if not paths:
        return ["--"]
    cleaned = [p for p in (_clean_path(str(p)) for p in paths) if p]
    if not cleaned:
        return ["--"]
    if len(cleaned) > _MAX_PATHSPECS:
        logger.debug("truncating %d pathspecs to %d", len(cleaned), _MAX_PATHSPECS)
        cleaned = cleaned[:_MAX_PATHSPECS]
    return ["--", *cleaned]


def _read_commits(
    repo: GitRepo,
    *,
    since_days: int,
    max_commits: int,
    rev: str = "HEAD",
    paths: Sequence[str] | None = None,
    include_merges: bool = False,
    with_numstat: bool = True,
    timeout: int = DEFAULT_HISTORY_TIMEOUT,
) -> list[tuple[CommitMeta, list[_FileChange]]]:
    """Run one ``git log`` and return ``(commit, file changes)`` newest-first.

    This is the only place in the module that talks to git for a history walk, so the
    separator-safe format, the rename detection flag, the bounds and the failure handling
    all live in one place. A git failure (missing binary, unborn HEAD, bad revision) is
    logged and yields an empty list — a history signal is never worth aborting a scan for.
    """
    args: list[str] = [
        "log",
        f"--format={COMMIT_FORMAT}",
        "--no-color",
        "-n",
        str(max(1, int(max_commits))),
    ]
    if not include_merges:
        args.append("--no-merges")
    args.extend(_since_arg(since_days))
    if with_numstat:
        # -M asks for rename detection: without it a pure rename reads as a full delete
        # plus a full add and multiplies the file's apparent churn.
        args.extend(["--numstat", "-z", "-M", "--no-ext-diff", "--no-textconv"])
    args.append(rev)
    args.extend(_pathspec_args(paths))

    try:
        output = repo.run(*args, timeout=timeout, check=False)
    except GitError as exc:
        logger.warning("git log failed in %s: %s", repo.path, exc)
        return []
    if not output.ok:
        logger.warning("git log failed in %s: %s", repo.path, output.stderr)
        return []

    raw = output.stdout.decode("utf-8", "replace")
    commits: list[tuple[CommitMeta, list[_FileChange]]] = []
    for chunk in raw.split(_RECORD):
        if not chunk.strip():
            continue
        meta = _parse_commit_record(chunk)
        if meta is None:
            logger.debug("skipping unparseable commit record (%d chars)", len(chunk))
            continue
        _, separator, tail = chunk.partition(_GROUP)
        changes = _parse_numstat(tail) if (separator and with_numstat) else []
        commits.append((meta, changes))
    return commits


def _shallow_guard(repo: GitRepo, function: str) -> bool:
    """Log and report whether ``repo`` is too shallow to mine history from."""
    try:
        shallow = repo.is_shallow
    except GitError as exc:  # pragma: no cover - defensive
        logger.warning("could not determine clone depth of %s: %s", repo.path, exc)
        return True
    if shallow:
        logger.warning(
            "%s: %s is a shallow clone, history is unavailable (call unshallow() first)",
            function,
            repo.path,
        )
    return shallow


# ---------------------------------------------------------------------------
# Churn
# ---------------------------------------------------------------------------


def file_churn(
    repo: GitRepo,
    *,
    since_days: int = 90,
    max_commits: int = 5000,
    paths: Sequence[str] | None = None,
    include_merges: bool = False,
    timeout: int = DEFAULT_HISTORY_TIMEOUT,
) -> dict[str, ChurnStats]:
    """Per-file change statistics over a window, from a single ``git log --numstat`` pass.

    Feeds ``file_metrics.churn_30d`` / ``churn_90d`` / ``author_count`` /
    ``last_modified_at`` and the ``churn`` axis of
    :func:`codelens_analyzer.metrics.hotspots.rank_hotspots`, which accepts this mapping
    directly (it reads the ``commits`` attribute off each value).

    Renames are followed: ``-M`` is passed to git, and because the log is walked
    newest-first every historical name is folded into the file's *current* path, so a file
    renamed last week still reports the churn it accumulated under its old name.

    Binary files (``-\\t-`` in numstat) count towards :attr:`ChurnStats.commits` but
    contribute no insertions or deletions — there are no lines to count.

    Args:
        repo: An open, non-shallow :class:`~codelens_analyzer.git.repo.GitRepo`.
        since_days: Size of the window in days; ``<= 0`` means the whole available history.
        max_commits: Hard cap on the commits inspected (newest first).
        paths: Optional pathspec filter. Capped at 100 entries to keep the command line
            within the Windows limit; ``None`` (the default) covers the whole repository.
        include_merges: Merge commits are excluded by default because git reports no
            per-file diff for them, so they would inflate nothing but the commit count.
        timeout: Seconds before the git process group is killed.

    Returns:
        ``current_path -> ChurnStats``. Empty on a shallow clone or a git failure.
    """
    if _shallow_guard(repo, "file_churn"):
        return {}

    commits = _read_commits(
        repo,
        since_days=since_days,
        max_commits=max_commits,
        paths=paths,
        include_merges=include_merges,
        timeout=timeout,
    )
    stats: dict[str, ChurnStats] = {}
    aliases = _PathAliases()
    for meta, changes in commits:
        author = _identity(meta)
        moment = _timestamp(meta)
        for change in changes:
            key = aliases.record(change)
            if not key:
                continue
            entry = stats.get(key)
            if entry is None:
                entry = ChurnStats()
                stats[key] = entry
            entry.commits += 1
            entry.insertions += change.insertions
            entry.deletions += change.deletions
            entry.authors.add(author)
            if moment is not None:
                if entry.last_modified is None or moment > entry.last_modified:
                    entry.last_modified = moment
                if entry.first_seen is None or moment < entry.first_seen:
                    entry.first_seen = moment
    logger.debug(
        "file_churn: %d files over %d commits (since_days=%s)", len(stats), len(commits), since_days
    )
    return stats


# ---------------------------------------------------------------------------
# Logical coupling
# ---------------------------------------------------------------------------


def co_change(
    repo: GitRepo,
    *,
    since_days: int = 180,
    min_support: int = 3,
    max_commits: int = 3000,
    max_files_per_commit: int = MAX_FILES_PER_COMMIT,
    max_pairs: int = MAX_PAIRS,
    limit: int | None = None,
    include_merges: bool = False,
    timeout: int = DEFAULT_HISTORY_TIMEOUT,
) -> list[CoChangePair]:
    """Find files that keep changing together — coupling with no edge in the graph.

    A schema and its migration, a handler and its client, a config and its consumer: the
    dependency graph shows nothing between them, yet changing one without the other breaks
    production. Co-change is how the product catches that, and it is the evidence behind
    the "you changed A but not B" finding.

    Commits touching more than ``max_files_per_commit`` files are skipped entirely —
    including from the per-file counts, so ``support``, ``confidence`` and ``lift`` all
    share one consistent denominator ``N`` (the number of commits actually considered).

    Args:
        repo: An open, non-shallow repository.
        since_days: Window in days; ``<= 0`` means all available history.
        min_support: Minimum :attr:`CoChangePair.together` — a **commit count**, not a
            fraction. Pairs seen in fewer commits are dropped.
        max_commits: Hard cap on commits inspected.
        max_files_per_commit: Sweep-commit filter, see above.
        max_pairs: Memory guard; once this many distinct pairs exist no new pair is
            admitted, though existing ones keep counting.
        limit: Optional cap on the number of pairs returned (the strongest ones).
        include_merges: Merge commits carry no per-file diff and are excluded by default.
        timeout: Seconds before the git process group is killed.

    Returns:
        Pairs sorted by descending ``together``, then descending ``confidence``, then
        path — deterministic, with ``path_a < path_b`` in every pair. Empty on a shallow
        clone or a git failure.
    """
    if _shallow_guard(repo, "co_change"):
        return []

    commits = _read_commits(
        repo,
        since_days=since_days,
        max_commits=max_commits,
        include_merges=include_merges,
        timeout=timeout,
    )
    file_counts: dict[str, int] = {}
    pair_counts: dict[tuple[str, str], int] = {}
    aliases = _PathAliases()
    considered = 0
    skipped_sweeps = 0

    for _meta, changes in commits:
        touched = {path for path in (aliases.record(change) for change in changes) if path}
        if not touched:
            continue
        if len(touched) > max(1, int(max_files_per_commit)):
            skipped_sweeps += 1
            continue
        considered += 1
        for path in touched:
            file_counts[path] = file_counts.get(path, 0) + 1
        if len(touched) < 2:
            continue
        # sorted() + combinations() yields each pair exactly once with path_a < path_b.
        for path_a, path_b in combinations(sorted(touched), 2):
            key = (path_a, path_b)
            existing = pair_counts.get(key)
            if existing is None:
                if len(pair_counts) >= max_pairs:
                    continue
                pair_counts[key] = 1
            else:
                pair_counts[key] = existing + 1

    if considered == 0:
        logger.debug("co_change: no usable commits (%d sweeps skipped)", skipped_sweeps)
        return []

    total = float(considered)
    threshold = max(1, int(min_support))
    pairs: list[CoChangePair] = []
    for (path_a, path_b), together in pair_counts.items():
        if together < threshold:
            continue
        count_a = file_counts.get(path_a, together)
        count_b = file_counts.get(path_b, together)
        denominator = float(max(count_a, count_b)) or 1.0
        product = float(count_a * count_b) or 1.0
        pairs.append(
            CoChangePair(
                path_a=path_a,
                path_b=path_b,
                together=together,
                support=together / total,
                confidence=together / denominator,
                lift=(together * total) / product,
            )
        )

    pairs.sort(key=lambda p: (-p.together, -p.confidence, p.path_a, p.path_b))
    if limit is not None and limit >= 0:
        pairs = pairs[:limit]
    logger.debug(
        "co_change: %d pairs from %d commits (%d sweeps skipped, %d pairs tracked)",
        len(pairs),
        considered,
        skipped_sweeps,
        len(pair_counts),
    )
    return pairs


# ---------------------------------------------------------------------------
# Ownership
# ---------------------------------------------------------------------------


def author_stats(
    repo: GitRepo,
    path: str | None = None,
    *,
    since_days: int = 365,
    max_commits: int = 5000,
    include_merges: bool = False,
    timeout: int = DEFAULT_HISTORY_TIMEOUT,
) -> AuthorStats:
    """Who owns a repository, or one path inside it.

    **Bus factor** is the smallest number of authors whose combined share of the commits
    in the window exceeds 50% — the number of people who would have to disappear before
    the majority of a file's knowledge went with them. One author who made 8 of 10 commits
    gives a bus factor of 1; four authors at 25% each give 3 (25 + 25 + 25 = 75% > 50%,
    while two only reach 50%, which is not *more* than half). No commits gives 0.

    Args:
        repo: An open, non-shallow repository.
        path: Optional file or directory pathspec; ``None`` covers the whole repository.
        since_days: Window in days; ``<= 0`` means all available history.
        max_commits: Hard cap on commits inspected.
        include_merges: Merge commits are excluded by default — merging somebody else's
            branch is not authorship of the code inside it.
        timeout: Seconds before the git process group is killed.

    Returns:
        An :class:`AuthorStats`; empty (``commits=0``, ``bus_factor=0``) on a shallow
        clone, a git failure, or a path with no history in the window.
    """
    if _shallow_guard(repo, "author_stats"):
        return AuthorStats()

    commits = _read_commits(
        repo,
        since_days=since_days,
        max_commits=max_commits,
        paths=[path] if path else None,
        include_merges=include_merges,
        with_numstat=False,
        timeout=timeout,
    )
    counts: dict[str, int] = {}
    for meta, _changes in commits:
        author = _identity(meta)
        counts[author] = counts.get(author, 0) + 1

    total = sum(counts.values())
    if total == 0:
        return AuthorStats()

    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ownership = {author: count / total for author, count in ranked}

    accumulated = 0.0
    bus_factor = 0
    for _author, share in ownership.items():
        accumulated += share
        bus_factor += 1
        if accumulated > 0.5:
            break

    return AuthorStats(
        authors=[author for author, _count in ranked],
        top_author=ranked[0][0],
        bus_factor=bus_factor,
        ownership=ownership,
        commits=total,
    )


# ---------------------------------------------------------------------------
# Fix commits and defect density
# ---------------------------------------------------------------------------


def recent_fix_commits(
    repo: GitRepo,
    since_days: int = 365,
    *,
    max_commits: int = 5000,
    include_merges: bool = False,
    timeout: int = DEFAULT_HISTORY_TIMEOUT,
) -> list[str]:
    """SHAs of commits whose subject line looks like a bug fix.

    The subject-line heuristic (:data:`FIX_SUBJECT_PATTERN`) is the "SZZ-lite" signal the
    ML dataset builder and :func:`defect_density` are both built on. Only the **subject**
    is matched, never the body: a body routinely quotes an issue template, a stack trace
    or a checklist full of the word "fix" without the commit being one.

    Args:
        repo: An open, non-shallow repository.
        since_days: Window in days; ``<= 0`` means all available history.
        max_commits: Hard cap on commits inspected.
        include_merges: Merge commits are excluded by default.
        timeout: Seconds before the git process group is killed.

    Returns:
        Full 40-character SHAs, newest first. Empty on a shallow clone or a git failure.
    """
    if _shallow_guard(repo, "recent_fix_commits"):
        return []

    commits = _read_commits(
        repo,
        since_days=since_days,
        max_commits=max_commits,
        include_merges=include_merges,
        with_numstat=False,
        timeout=timeout,
    )
    return [meta.sha for meta, _changes in commits if FIX_SUBJECT_PATTERN.search(meta.subject)]


def defect_density(
    repo: GitRepo,
    since_days: int = 365,
    *,
    max_commits: int = 5000,
    include_merges: bool = False,
    timeout: int = DEFAULT_HISTORY_TIMEOUT,
) -> dict[str, int]:
    """Count, per file, how many fix commits touched it.

    This is the ``defects`` axis of :func:`~codelens_analyzer.metrics.hotspots.hotspot_score`
    and the strongest single historical predictor of the next defect: bugs cluster, and
    they cluster in the files that have already been fixed. Renames are followed exactly
    as in :func:`file_churn`, so the count survives a file being moved.

    Merge commits are excluded because git reports no per-file diff for them; a squash-
    merged fix is attributed to the squash commit itself, which does have one.

    Args:
        repo: An open, non-shallow repository.
        since_days: Window in days; ``<= 0`` means all available history.
        max_commits: Hard cap on commits inspected.
        include_merges: See above; changing this attributes nothing extra by default.
        timeout: Seconds before the git process group is killed.

    Returns:
        ``current_path -> number of fix commits``. Files never touched by a fix commit are
        absent rather than present with ``0``. Empty on a shallow clone or a git failure.
    """
    if _shallow_guard(repo, "defect_density"):
        return {}

    commits = _read_commits(
        repo,
        since_days=since_days,
        max_commits=max_commits,
        include_merges=include_merges,
        timeout=timeout,
    )
    density: dict[str, int] = {}
    aliases = _PathAliases()
    for meta, changes in commits:
        # Renames must be recorded for every commit, fix or not, or the alias chain breaks.
        touched = {path for path in (aliases.record(change) for change in changes) if path}
        if not FIX_SUBJECT_PATTERN.search(meta.subject):
            continue
        for path in touched:
            density[path] = density.get(path, 0) + 1
    logger.debug("defect_density: %d files with fixes over %d commits", len(density), len(commits))
    return density


# ---------------------------------------------------------------------------
# Per-commit feature vector (consumed by codelens_ml)
# ---------------------------------------------------------------------------


def _author_experience(repo: GitRepo, sha: str, meta: CommitMeta, *, timeout: int) -> int:
    """Number of commits this author landed *before* ``sha``.

    ``git rev-list --count --author=<x> --fixed-strings <sha>`` counts commits by the
    author reachable from ``sha`` inclusive, so one is subtracted. ``--fixed-strings``
    matters: ``--author`` is otherwise a regular expression, and a ``+`` in a GitHub
    noreply address (``1234+user@users.noreply.github.com``) would change its meaning.
    """
    needle = (meta.author_email or meta.author_name or "").strip()
    if not needle:
        return 0
    try:
        output = repo.run(
            "rev-list",
            "--count",
            "--fixed-strings",
            f"--author={needle}",
            sha,
            timeout=timeout,
            check=False,
        )
    except GitError as exc:
        logger.debug("author experience lookup failed for %s: %s", sha[:12], exc)
        return 0
    if not output.ok:
        logger.debug("author experience lookup failed for %s: %s", sha[:12], output.stderr)
        return 0
    try:
        return max(0, int(output.text.strip()) - 1)
    except ValueError:
        return 0


def _path_history(
    repo: GitRepo,
    sha: str,
    paths: Sequence[str],
    moment: datetime | None,
    *,
    history_limit: int,
    timeout: int,
) -> tuple[int, int, int]:
    """Return ``(distinct authors, churn_30d, churn_90d)`` for a commit's own files.

    All three are *causal*: only commits strictly older than ``sha`` are counted, so a
    feature vector built today matches the one that would have been built the moment the
    commit landed. Without that, a model trained on this data leaks the future and scores
    beautifully offline while predicting nothing in production.
    """
    if not paths:
        return 1, 0, 0
    commits = _read_commits(
        repo,
        since_days=0,
        max_commits=history_limit,
        rev=sha,
        paths=paths,
        with_numstat=False,
        timeout=timeout,
    )
    authors: set[str] = set()
    churn_30 = 0
    churn_90 = 0
    cutoff_30 = moment - timedelta(days=30) if moment is not None else None
    cutoff_90 = moment - timedelta(days=90) if moment is not None else None
    for meta, _changes in commits:
        authors.add(_identity(meta))
        if meta.sha == sha:
            continue
        when = _timestamp(meta)
        if when is None or moment is None or when >= moment:
            continue
        if cutoff_30 is not None and when >= cutoff_30:
            churn_30 += 1
        if cutoff_90 is not None and when >= cutoff_90:
            churn_90 += 1
    return max(1, len(authors)), churn_30, churn_90


def commit_features(
    repo: GitRepo,
    sha: str,
    *,
    history_limit: int = 500,
    timeout: int = DEFAULT_HISTORY_TIMEOUT,
) -> dict[str, Any]:
    """Build the per-commit feature record consumed by ``codelens_ml``.

    Every key of ``codelens_ml.features.FEATURE_NAMES`` is present, so the result can be
    handed straight to ``coerce_features`` / ``feature_vector`` / ``build_feature_frame``::

        from codelens_ml.features import feature_vector
        vector = feature_vector(commit_features(repo, sha))

    Filled from git:
        ``lines_added``, ``lines_removed``, ``files_changed``, ``entropy`` (Shannon over
        the per-file share of changed lines), ``hour_of_day`` and ``is_weekend`` (from the
        author's own timezone offset, matching ``codelens_ml.dataset``), ``test_ratio``,
        ``author_count`` (distinct authors who have touched these files) and
        ``churn_30d`` / ``churn_90d`` (earlier commits touching these files).

    Emitted as ``0.0`` because they need the parsed dependency graph, which the indexer
    overlays afterwards: ``symbols_changed``, ``max_complexity``, ``avg_complexity``,
    ``fan_in``, ``fan_out``, ``dependency_count``, ``blast_radius``.

    Also emitted, outside ``FEATURE_NAMES``: ``author_experience`` (commits this author
    landed before this one), ``is_merge``, ``message_length``, ``looks_like_fix``,
    ``per_file_changes`` (which ``codelens_ml`` will re-derive ``entropy`` from if asked),
    and the metadata columns ``commit_sha``, ``committed_at``, ``author``,
    ``author_email``, ``subject``, ``is_fix``, ``paths``. Extra keys are ignored by
    ``coerce_features``, so they cost nothing downstream.

    Args:
        repo: An open, non-shallow repository.
        sha: Any revision expression git accepts; the resolved SHA is reported back in
            ``commit_sha``.
        history_limit: Cap on the commits read for the per-path author/churn features.
        timeout: Seconds before each git process group is killed.

    Returns:
        The feature mapping, or ``{}`` on a shallow clone (where the numbers would be
        wrong rather than merely small — the boundary commit appears to have created every
        file in the tree) or when ``sha`` cannot be read.
    """
    if _shallow_guard(repo, "commit_features"):
        return {}
    if not sha or not sha.strip():
        logger.warning("commit_features: empty revision")
        return {}

    try:
        output = repo.run(
            "show",
            f"--format={COMMIT_FORMAT}",
            "--numstat",
            "-z",
            "-M",
            "--no-color",
            "--no-notes",
            "--no-ext-diff",
            "--no-textconv",
            sha.strip(),
            timeout=timeout,
            check=False,
        )
    except GitError as exc:
        logger.warning("commit_features: git show failed for %s: %s", sha[:12], exc)
        return {}
    if not output.ok:
        logger.warning("commit_features: %s is not readable: %s", sha[:12], output.stderr)
        return {}

    raw = output.stdout.decode("utf-8", "replace")
    record = raw.split(_RECORD, 1)[-1]
    meta = _parse_commit_record(record)
    if meta is None:
        logger.warning("commit_features: could not parse metadata for %s", sha[:12])
        return {}
    _, separator, tail = record.partition(_GROUP)
    changes = _parse_numstat(tail) if separator else []

    per_file: dict[str, int] = {}
    insertions = 0
    deletions = 0
    for change in changes:
        changed = change.insertions + change.deletions
        per_file[change.path] = per_file.get(change.path, 0) + changed
        insertions += change.insertions
        deletions += change.deletions

    paths = sorted(per_file)
    moment = _timestamp(meta)
    test_files = sum(1 for path in paths if is_test_path(path))
    author_count, churn_30d, churn_90d = _path_history(
        repo,
        meta.sha,
        paths,
        moment,
        history_limit=history_limit,
        timeout=timeout,
    )
    message = (meta.message or "").strip()
    looks_like_fix = bool(FIX_SUBJECT_PATTERN.search(meta.subject))

    features: dict[str, Any] = {
        "lines_added": float(insertions),
        "lines_removed": float(deletions),
        "files_changed": float(len(paths)),
        "churn_30d": float(churn_30d),
        "churn_90d": float(churn_90d),
        "author_count": float(author_count),
        "test_ratio": (test_files / len(paths)) if paths else 0.0,
        "is_weekend": 1.0 if (moment is not None and moment.weekday() >= 5) else 0.0,
        "hour_of_day": float(moment.hour) if moment is not None else 0.0,
        "entropy": shannon_entropy(per_file.values()),
    }
    for name in _GRAPH_DERIVED_FEATURES:
        features[name] = 0.0

    experience = _author_experience(repo, meta.sha, meta, timeout=timeout)
    features.update(
        {
            "author_experience": float(experience),
            "is_merge": bool(meta.is_merge),
            "message_length": len(message),
            "looks_like_fix": looks_like_fix,
            "per_file_changes": per_file,
            "commit_sha": meta.sha,
            "committed_at": moment.isoformat() if moment is not None else None,
            "author": meta.author_name,
            "author_email": meta.author_email,
            "subject": meta.subject,
            "is_fix": looks_like_fix,
            "paths": paths,
        }
    )
    return features
