from __future__ import annotations

# The CodeLens git layer: clone, diff, mine history.
#
# Three modules, in the order an analysis uses them:
#
#   repo.py     getting a working copy and reading out of it — clone, shallow-fetch a
#               missing commit, merge-base, list a tree, read a blob. Every git process in
#               the analyzer is spawned here, with SAFETY_CONFIG, a timeout and token
#               scrubbing; nothing else shells out to git.
#   diff.py     what changed between two commits — per-file change type, exact changed
#               line numbers, and the signature-change engine that decides whether a
#               declaration's *contract* broke for its callers.
#   history.py  what the past says about the risk — churn, logical coupling, ownership,
#               fix commits and the per-commit feature vector the ML model consumes.
#
# Typical use from the analysis orchestrator::
#
#     from codelens_analyzer.git import diff, file_churn, temporary_clone
#
#     with temporary_clone(clone_url, token=token, depth=1) as repo:
#         repo.ensure_commits(base_sha, head_sha)      # deepens the shallow clone
#         result = diff(repo, base_sha, head_sha, merge_base=True)
#         churn = file_churn(repo, since_days=90)      # {} unless the clone was deepened
#
# Note the ordering trap that shape avoids: a shallow clone has no history, so every
# `history.py` entry point returns an empty result (and logs a warning) until
# `ensure_commits` / `unshallow` has run. That is deliberate — a truncated history yields
# numbers that are *wrong*, not merely small.
#
# `import git` inside this package resolves to the top-level GitPython distribution, not
# to this package: Python 3 uses absolute imports, so the name never shadows it.
import logging

from .diff import (
    CHANGE_KINDS,
    MAX_PATCH_BYTES,
    ParameterInfo,
    SymbolChange,
    changed_line_ranges,
    classify_change,
    compute_diff_base,
    diff,
    diff_symbols,
    parse_parameters,
    parse_patch,
    parse_unified_patch,
    symbols_touched,
)
from .history import (
    DEFAULT_HISTORY_TIMEOUT,
    FIX_SUBJECT_PATTERN,
    MAX_FILES_PER_COMMIT,
    MAX_PAIRS,
    AuthorStats,
    ChurnStats,
    CoChangePair,
    author_stats,
    co_change,
    commit_features,
    defect_density,
    file_churn,
    recent_fix_commits,
    shannon_entropy,
)
from .repo import (
    DEFAULT_CLONE_TIMEOUT,
    DEFAULT_GIT_TIMEOUT,
    REDACTED,
    SAFETY_CONFIG,
    CloneError,
    CommitMeta,
    CommitNotFoundError,
    GitCommandFailed,
    GitError,
    GitOutput,
    GitRepo,
    GitTimeoutError,
    MergeBaseNotFound,
    authenticated_url,
    git_available,
    remove_tree,
    run_git,
    scrub_secrets,
    temporary_clone,
    unquote_git_path,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CHANGE_KINDS",
    "DEFAULT_CLONE_TIMEOUT",
    "DEFAULT_GIT_TIMEOUT",
    "DEFAULT_HISTORY_TIMEOUT",
    "FIX_SUBJECT_PATTERN",
    "MAX_FILES_PER_COMMIT",
    "MAX_PAIRS",
    "MAX_PATCH_BYTES",
    "REDACTED",
    "SAFETY_CONFIG",
    "AuthorStats",
    "ChurnStats",
    "CloneError",
    "CoChangePair",
    "CommitMeta",
    "CommitNotFoundError",
    "GitCommandFailed",
    "GitError",
    "GitOutput",
    "GitRepo",
    "GitTimeoutError",
    "MergeBaseNotFound",
    "ParameterInfo",
    "SymbolChange",
    "authenticated_url",
    "author_stats",
    "changed_line_ranges",
    "classify_change",
    "co_change",
    "commit_features",
    "compute_diff_base",
    "defect_density",
    "diff",
    "diff_symbols",
    "file_churn",
    "git_available",
    "parse_parameters",
    "parse_patch",
    "parse_unified_patch",
    "recent_fix_commits",
    "remove_tree",
    "run_git",
    "scrub_secrets",
    "shannon_entropy",
    "symbols_touched",
    "temporary_clone",
    "unquote_git_path",
]
