from __future__ import annotations

# Safety layer of the CodeLens analyzer.
#
# Two concerns, both applied to *untrusted* input — a cloned pull-request branch:
#
#   * `limits`    — repository size / file count / path depth ceilings and `SafeWalk`,
#                   a symlink-proof, traversal-proof filesystem walker.
#   * `redaction` — credential scrubbing for every log line, LLM prompt and stored
#                   evidence blob.
#
# Importing this package is cheap and pulls in nothing beyond the standard library.
from .limits import (
    BOMB_DEPTH_FACTOR,
    BOMB_FILE_COUNT_FACTOR,
    BOMB_GIT_EXPANSION_RATIO,
    BOMB_MAX_DIR_ENTRIES,
    BOMB_SIZE_FACTOR,
    DEFAULT_LIMITS,
    HASH_CHUNK_BYTES,
    RepoLimits,
    RepoTooLargeError,
    SafeWalk,
    SecurityLimitError,
    TooManyFilesError,
    TreeStats,
    UnsafePathError,
    WalkStats,
    check_file,
    check_repo_size,
    detect_archive_bomb,
    is_safe_path,
    scan_tree,
    total_size,
)
from .redaction import (
    REDACTION_PLACEHOLDER,
    SECRET_PATTERNS,
    SENSITIVE_KEY_TOKENS,
    SecretPattern,
    contains_secret,
    find_secrets,
    redact_mapping,
    redact_secrets,
    redact_sequence,
)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "BOMB_DEPTH_FACTOR",
    "BOMB_FILE_COUNT_FACTOR",
    "BOMB_GIT_EXPANSION_RATIO",
    "BOMB_MAX_DIR_ENTRIES",
    "BOMB_SIZE_FACTOR",
    "DEFAULT_LIMITS",
    "HASH_CHUNK_BYTES",
    "REDACTION_PLACEHOLDER",
    "SECRET_PATTERNS",
    "SENSITIVE_KEY_TOKENS",
    "RepoLimits",
    "RepoTooLargeError",
    "SafeWalk",
    "SecretPattern",
    "SecurityLimitError",
    "TooManyFilesError",
    "TreeStats",
    "UnsafePathError",
    "WalkStats",
    "check_file",
    "check_repo_size",
    "contains_secret",
    "detect_archive_bomb",
    "find_secrets",
    "is_safe_path",
    "redact_mapping",
    "redact_secrets",
    "redact_sequence",
    "scan_tree",
    "total_size",
]
