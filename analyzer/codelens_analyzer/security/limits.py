from __future__ import annotations

# Repository safety limits and the hardened filesystem walker.
#
# The analyzer runs untrusted content: anybody can open a pull request against a repo the
# GitHub App is installed on, and the worker then clones and walks that tree. Everything
# in this module exists to keep one hostile (or merely enormous) repository from taking a
# worker down:
#
#   * hard ceilings on repository size, file size, file count, path depth and total LOC;
#   * `SafeWalk`, an `os.scandir` walker that never follows a symlink and verifies that
#     every yielded path really lives under the repository root, so a `ln -s /etc` or a
#     `../../` entry from an extracted archive cannot escape the clone directory;
#   * archive/zip-bomb heuristics for trees that expand absurdly relative to their
#     packed form.
#
# Nothing here ever opens a file for anything but reading bytes, and no repository code is
# executed. Every limit is a *policy value* on `RepoLimits`, so the backend can pass the
# operator-configured `settings.max_repo_size_mb` / `max_file_size_kb` / `max_files_per_repo`
# straight through.
import hashlib
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from ..languages import (
    DEFAULT_IGNORE_DIRS,
    detect_language,
    is_generated_path,
    is_test_path,
    is_vendored_path,
    normalize_path,
    should_index,
)
from ..models import DiscoveredFile

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "BOMB_DEPTH_FACTOR",
    "BOMB_FILE_COUNT_FACTOR",
    "BOMB_GIT_EXPANSION_RATIO",
    "BOMB_MAX_DIR_ENTRIES",
    "BOMB_SIZE_FACTOR",
    "HASH_CHUNK_BYTES",
    "RepoLimits",
    "RepoTooLargeError",
    "SafeWalk",
    "SecurityLimitError",
    "TooManyFilesError",
    "TreeStats",
    "UnsafePathError",
    "WalkStats",
    "check_file",
    "check_repo_size",
    "detect_archive_bomb",
    "is_safe_path",
    "scan_tree",
    "total_size",
]

#: Read granularity for streaming content hashes (64 KiB).
HASH_CHUNK_BYTES = 64 * 1024

#: A tree with more than ``max_files * BOMB_FILE_COUNT_FACTOR`` entries is a bomb.
BOMB_FILE_COUNT_FACTOR = 4

#: A tree larger than ``max_repo_size_mb * BOMB_SIZE_FACTOR`` is a bomb.
BOMB_SIZE_FACTOR = 4

#: A tree nested deeper than ``max_path_depth * BOMB_DEPTH_FACTOR`` is a bomb.
BOMB_DEPTH_FACTOR = 2

#: A single directory holding this many entries is pathological, not organic.
BOMB_MAX_DIR_ENTRIES = 50_000

#: Working tree bytes per byte of ``.git`` before the checkout looks like a bomb.
BOMB_GIT_EXPANSION_RATIO = 200.0


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SecurityLimitError(Exception):
    """Base class for every repository safety-limit violation.

    The backend maps this onto ``AnalysisError`` so a job fails cleanly with an operator
    readable reason instead of an unbounded scan.
    """


class RepoTooLargeError(SecurityLimitError):
    """The repository exceeds the configured size (bytes) or total-LOC budget."""


class TooManyFilesError(SecurityLimitError):
    """The repository contains more files than :attr:`RepoLimits.max_files`."""


class UnsafePathError(SecurityLimitError):
    """A path escaped the repository root (symlink, ``..`` traversal or absolute entry)."""


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RepoLimits:
    """Hard ceilings applied to any repository the analyzer touches.

    Defaults mirror ``app.core.config.Settings`` (``max_repo_size_mb``,
    ``max_file_size_kb``, ``max_files_per_repo``) so the backend can construct this from
    settings without translation.

    Attributes:
        max_repo_size_mb: Total on-disk size of the checkout, in megabytes.
        max_file_size_kb: Largest individual file that will be read/parsed, in kilobytes.
        max_files: Maximum number of files yielded by a walk.
        max_path_depth: Maximum number of path segments below the root.
        max_total_loc: Maximum sum of physical lines across all walked files.
        max_symlink_follow: Number of symlinks a walk may follow. ``0`` — the default and
            the only value used in production — means symlinks are never followed.
        allowed_languages: When set, only files whose detected language is in this set are
            yielded by :class:`SafeWalk`.
    """

    max_repo_size_mb: int = 500
    max_file_size_kb: int = 1024
    max_files: int = 20000
    max_path_depth: int = 25
    max_total_loc: int = 3_000_000
    max_symlink_follow: int = 0
    allowed_languages: frozenset[str] | None = None

    @property
    def max_repo_size_bytes(self) -> int:
        """:attr:`max_repo_size_mb` expressed in bytes."""
        return max(0, self.max_repo_size_mb) * 1024 * 1024

    @property
    def max_file_size_bytes(self) -> int:
        """:attr:`max_file_size_kb` expressed in bytes."""
        return max(0, self.max_file_size_kb) * 1024


DEFAULT_LIMITS = RepoLimits()


def _resolve_limits(limits: RepoLimits | None) -> RepoLimits:
    return limits if limits is not None else DEFAULT_LIMITS


# ---------------------------------------------------------------------------
# Path safety
# ---------------------------------------------------------------------------


def _normcase(path: str) -> str:
    """Case-fold and separator-normalise a real path for containment comparison."""
    return os.path.normcase(os.path.normpath(path))


def is_safe_path(root: str | os.PathLike[str], candidate: str | os.PathLike[str]) -> bool:
    """True when ``candidate`` really resolves to a location inside ``root``.

    Both paths are resolved with :func:`os.path.realpath`, so symlinks, ``..`` segments
    and Windows junctions are all collapsed before the containment test. The root itself
    is allowed (``is_safe_path(root, root)`` is ``True``).

    This is the last line of defence against path traversal: even if a walker or a tool
    hands us ``repo/link -> /etc/shadow``, the resolved path is not under the resolved
    root and the file is refused.
    """
    try:
        real_root = _normcase(os.path.realpath(str(root)))
        real_candidate = _normcase(os.path.realpath(str(candidate)))
    except (OSError, ValueError):  # pragma: no cover - platform dependent
        return False
    if real_candidate == real_root:
        return True
    prefix = real_root if real_root.endswith(os.sep) else real_root + os.sep
    return real_candidate.startswith(prefix)


def check_file(
    path: str | os.PathLike[str],
    limits: RepoLimits | None = None,
    *,
    root: str | os.PathLike[str] | None = None,
) -> None:
    """Validate a single file against the size and containment limits.

    Args:
        path: File to check.
        limits: Policy to apply; :data:`DEFAULT_LIMITS` when omitted.
        root: Optional repository root. When given, the file must resolve inside it.

    Raises:
        UnsafePathError: The file is a symlink (and following is disabled), or it resolves
            outside ``root``.
        RepoTooLargeError: The file is larger than :attr:`RepoLimits.max_file_size_bytes`.
    """
    resolved = _resolve_limits(limits)
    file_path = Path(path)
    if root is not None and not is_safe_path(root, file_path):
        raise UnsafePathError(f"path escapes repository root: {file_path}")
    try:
        if file_path.is_symlink() and resolved.max_symlink_follow <= 0:
            raise UnsafePathError(f"symlinks are not followed: {file_path}")
        size = file_path.stat().st_size
    except OSError as exc:
        raise UnsafePathError(f"cannot stat {file_path}: {exc}") from exc
    if size > resolved.max_file_size_bytes:
        raise RepoTooLargeError(
            f"{file_path} is {size} bytes, above the {resolved.max_file_size_bytes} byte limit"
        )


# ---------------------------------------------------------------------------
# Tree measurement
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TreeStats:
    """Aggregate facts about a directory tree, produced by :func:`scan_tree`."""

    files: int = 0
    directories: int = 0
    bytes_total: int = 0
    max_depth: int = 0
    max_dir_entries: int = 0
    largest_file_bytes: int = 0
    symlinks: int = 0
    errors: int = 0
    aborted: bool = False


def scan_tree(
    root: str | os.PathLike[str],
    *,
    stop_bytes: int | None = None,
    stop_files: int | None = None,
    skip_dirs: frozenset[str] | None = None,
) -> TreeStats:
    """Measure a directory tree without following symlinks.

    The walk is iterative (no recursion limit to hit) and aborts early once ``stop_bytes``
    or ``stop_files`` is exceeded, so the "is this repository too big" question is cheap
    even for a 50 GB clone.

    Args:
        root: Directory to measure.
        stop_bytes: Abort once the accumulated size exceeds this many bytes.
        stop_files: Abort once this many files have been counted.
        skip_dirs: Directory names to skip entirely. ``None`` measures everything,
            including ``.git`` — that is what "repository size" means on disk.

    Returns:
        A :class:`TreeStats` with ``aborted=True`` when a stop condition was hit.
    """
    stats = TreeStats()
    root_path = Path(root)
    stack: list[tuple[Path, int]] = [(root_path, 0)]
    while stack:
        current, depth = stack.pop()
        stats.max_depth = max(stats.max_depth, depth)
        try:
            with os.scandir(current) as entries:
                count = 0
                for entry in entries:
                    count += 1
                    try:
                        if entry.is_symlink():
                            stats.symlinks += 1
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if skip_dirs and entry.name in skip_dirs:
                                continue
                            stats.directories += 1
                            stack.append((Path(entry.path), depth + 1))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        size = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        stats.errors += 1
                        continue
                    stats.files += 1
                    stats.bytes_total += size
                    stats.largest_file_bytes = max(stats.largest_file_bytes, size)
                    if stop_bytes is not None and stats.bytes_total > stop_bytes:
                        stats.aborted = True
                        return stats
                    if stop_files is not None and stats.files > stop_files:
                        stats.aborted = True
                        return stats
                stats.max_dir_entries = max(stats.max_dir_entries, count)
        except OSError as exc:
            stats.errors += 1
            logger.debug("cannot scan %s: %s", current, exc)
    return stats


def total_size(root: str | os.PathLike[str]) -> int:
    """Return the total size in bytes of every regular file under ``root``.

    Symlinks are counted as entries but never traversed, so a link loop cannot make this
    run forever and a link to ``/`` cannot inflate the number.
    """
    return scan_tree(root).bytes_total


def check_repo_size(root: str | os.PathLike[str], limits: RepoLimits | None = None) -> None:
    """Assert that a cloned repository fits inside the configured budget.

    Args:
        root: Repository root (the clone directory).
        limits: Policy to apply; :data:`DEFAULT_LIMITS` when omitted.

    Raises:
        UnsafePathError: ``root`` does not exist or is not a directory.
        RepoTooLargeError: The checkout exceeds :attr:`RepoLimits.max_repo_size_bytes`.
        TooManyFilesError: The checkout holds more than :attr:`RepoLimits.max_files`
            files (``.git`` internals excluded — they are storage, not source).
    """
    resolved = _resolve_limits(limits)
    root_path = Path(root)
    if not root_path.is_dir():
        raise UnsafePathError(f"repository root is not a directory: {root_path}")

    size_stats = scan_tree(root_path, stop_bytes=resolved.max_repo_size_bytes)
    if size_stats.aborted or size_stats.bytes_total > resolved.max_repo_size_bytes:
        raise RepoTooLargeError(
            f"repository at {root_path} exceeds the "
            f"{resolved.max_repo_size_mb} MB limit "
            f"(measured at least {size_stats.bytes_total} bytes)"
        )

    file_stats = scan_tree(
        root_path,
        stop_files=resolved.max_files,
        skip_dirs=DEFAULT_IGNORE_DIRS,
    )
    if file_stats.aborted or file_stats.files > resolved.max_files:
        raise TooManyFilesError(
            f"repository at {root_path} contains more than {resolved.max_files} files"
        )
    logger.debug(
        "repo size check passed for %s: %d bytes, %d files",
        root_path,
        size_stats.bytes_total,
        file_stats.files,
    )


def detect_archive_bomb(root: str | os.PathLike[str], limits: RepoLimits | None = None) -> bool:
    """Heuristically decide whether a tree looks like a decompression/archive bomb.

    A repository is flagged when any of the following holds:

    * it holds more than ``max_files * 4`` files, or is more than ``4x`` the size limit;
    * it nests deeper than ``max_path_depth * 2`` levels;
    * a single directory contains more than 50 000 entries;
    * the working tree is more than 200x the size of its own ``.git`` directory, which is
      the signature of a checked-in archive that expands on checkout (git packs real
      source at roughly 3-10x, never 200x).

    Returns:
        ``True`` when the tree should be rejected before indexing. Detection is advisory:
        the caller decides whether to fail the job or fall back to a shallow scan.
    """
    resolved = _resolve_limits(limits)
    root_path = Path(root)
    if not root_path.is_dir():
        return False

    stats = scan_tree(
        root_path,
        stop_files=resolved.max_files * BOMB_FILE_COUNT_FACTOR,
        stop_bytes=resolved.max_repo_size_bytes * BOMB_SIZE_FACTOR,
    )
    reasons: list[str] = []
    if stats.aborted:
        reasons.append("tree exceeded the bomb scan budget")
    if stats.files > resolved.max_files * BOMB_FILE_COUNT_FACTOR:
        reasons.append(f"{stats.files} files")
    if stats.bytes_total > resolved.max_repo_size_bytes * BOMB_SIZE_FACTOR:
        reasons.append(f"{stats.bytes_total} bytes")
    if stats.max_depth > resolved.max_path_depth * BOMB_DEPTH_FACTOR:
        reasons.append(f"path depth {stats.max_depth}")
    if stats.max_dir_entries > BOMB_MAX_DIR_ENTRIES:
        reasons.append(f"{stats.max_dir_entries} entries in one directory")

    git_dir = root_path / ".git"
    if git_dir.is_dir():
        git_bytes = scan_tree(git_dir).bytes_total
        worktree_bytes = max(0, stats.bytes_total - git_bytes)
        if git_bytes > 0 and worktree_bytes / git_bytes > BOMB_GIT_EXPANSION_RATIO:
            reasons.append(f"working tree is {worktree_bytes / git_bytes:.0f}x the .git size")

    if reasons:
        logger.warning("archive-bomb heuristics tripped for %s: %s", root_path, "; ".join(reasons))
        return True
    return False


# ---------------------------------------------------------------------------
# SafeWalk
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class WalkStats:
    """Counters describing one :class:`SafeWalk` traversal."""

    files_yielded: int = 0
    files_skipped: int = 0
    dirs_skipped: int = 0
    symlinks_skipped: int = 0
    unsafe_paths: int = 0
    oversized: int = 0
    too_deep: int = 0
    read_errors: int = 0
    bytes_read: int = 0
    total_loc: int = 0
    skipped_paths: list[str] = field(default_factory=list)

    #: Upper bound on how many skipped paths are remembered for diagnostics.
    MAX_REMEMBERED_SKIPS = 100

    def note_skip(self, path: str) -> None:
        """Record a skipped path, keeping at most :data:`MAX_REMEMBERED_SKIPS` samples."""
        self.files_skipped += 1
        if len(self.skipped_paths) < self.MAX_REMEMBERED_SKIPS:
            self.skipped_paths.append(path)


class SafeWalk:
    """An `os.scandir` walker that refuses to leave the repository.

    Compared with :func:`os.walk` this walker:

    * **never follows a symlink** (``follow_symlinks=False`` everywhere, and
      :attr:`RepoLimits.max_symlink_follow` defaults to ``0``) and verifies with
      :func:`is_safe_path` that every yielded file really resolves under the root, so an
      attacker-controlled link cannot make the indexer read ``/etc/shadow`` or a host
      mount;
    * skips :data:`codelens_analyzer.languages.DEFAULT_IGNORE_DIRS` and — unless disabled
      — anything :func:`codelens_analyzer.languages.should_index` rejects;
    * enforces per-file size, path depth, file count and total-LOC limits;
    * streams each file once to compute its SHA-256 :attr:`DiscoveredFile.content_hash`
      and its physical line count, so the caller never needs a second read.

    The traversal is deterministic: directory entries are visited in sorted order.

    Example:
        >>> walk = SafeWalk("/tmp/codelens/repos/acme", RepoLimits())
        >>> files = list(walk)          # doctest: +SKIP
        >>> walk.stats.files_yielded    # doctest: +SKIP
        1284
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        limits: RepoLimits | None = None,
        *,
        compute_hash: bool = True,
        apply_index_filter: bool = True,
        raise_on_limit: bool = True,
    ) -> None:
        """Create a walker.

        Args:
            root: Repository root to walk.
            limits: Policy to apply; :data:`DEFAULT_LIMITS` when omitted.
            compute_hash: Stream each file to fill ``content_hash`` and count lines.
                Disable for a fast path-only inventory.
            apply_index_filter: Drop files rejected by
                :func:`codelens_analyzer.languages.should_index` (binaries, lockfiles,
                minified bundles, vendored trees).
            raise_on_limit: Raise :class:`TooManyFilesError` / :class:`RepoTooLargeError`
                when the file-count or LOC budget is exhausted. When ``False`` the walk
                simply stops, which suits best-effort previews.
        """
        self.root = Path(root)
        self.limits = _resolve_limits(limits)
        self.compute_hash = compute_hash
        self.apply_index_filter = apply_index_filter
        self.raise_on_limit = raise_on_limit
        self.stats = WalkStats()
        try:
            self._real_root = os.path.realpath(str(self.root))
        except OSError:  # pragma: no cover - platform dependent
            self._real_root = str(self.root)
        self._symlinks_followed = 0

    def __iter__(self) -> Iterator[DiscoveredFile]:
        """Yield every safe, in-policy file under the root."""
        return self.walk()

    def walk(self) -> Iterator[DiscoveredFile]:
        """Yield :class:`~codelens_analyzer.models.DiscoveredFile` objects, depth-first.

        Raises:
            UnsafePathError: The root itself is missing or is not a directory.
            TooManyFilesError: More than :attr:`RepoLimits.max_files` files were found and
                ``raise_on_limit`` is set.
            RepoTooLargeError: The total LOC budget was exhausted and ``raise_on_limit``
                is set.
        """
        if not self.root.is_dir():
            raise UnsafePathError(f"repository root is not a directory: {self.root}")

        stack: list[tuple[Path, int]] = [(self.root, 0)]
        while stack:
            directory, depth = stack.pop()
            for entry in self._iter_entries(directory):
                try:
                    is_symlink = entry.is_symlink()
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    self.stats.read_errors += 1
                    continue

                if is_symlink:
                    if not self._may_follow(entry.path):
                        self.stats.symlinks_skipped += 1
                        continue
                    # `is_dir` above was computed with follow_symlinks=False, which is
                    # always False for a link -- correct for deciding whether to *trust*
                    # the entry, wrong for deciding what it *is*. A link that cleared
                    # `_may_follow` has already been checked to resolve inside the root, so
                    # classify it by its target: without this, a directory symlink spent
                    # the follow budget and was then handed to `_build_file` as a file,
                    # which dropped it. `max_symlink_follow` therefore did nothing at all
                    # for directory links -- the only kind worth following.
                    try:
                        is_dir = entry.is_dir(follow_symlinks=True)
                    except OSError:
                        self.stats.read_errors += 1
                        continue

                if is_dir:
                    if entry.name in DEFAULT_IGNORE_DIRS:
                        self.stats.dirs_skipped += 1
                        continue
                    if depth + 1 > self.limits.max_path_depth:
                        self.stats.too_deep += 1
                        self.stats.dirs_skipped += 1
                        continue
                    stack.append((Path(entry.path), depth + 1))
                    continue

                discovered = self._build_file(entry, depth)
                if discovered is None:
                    continue

                self.stats.files_yielded += 1
                if self.stats.files_yielded > self.limits.max_files:
                    message = f"walk of {self.root} exceeded the {self.limits.max_files} file limit"
                    if self.raise_on_limit:
                        raise TooManyFilesError(message)
                    logger.warning("%s; stopping walk", message)
                    return
                if self.stats.total_loc > self.limits.max_total_loc:
                    message = (
                        f"walk of {self.root} exceeded the {self.limits.max_total_loc} LOC limit"
                    )
                    if self.raise_on_limit:
                        raise RepoTooLargeError(message)
                    logger.warning("%s; stopping walk", message)
                    return
                yield discovered

    # -- internals ---------------------------------------------------------

    def _iter_entries(self, directory: Path) -> list[os.DirEntry[str]]:
        """Return the entries of ``directory`` in deterministic order, never raising."""
        try:
            with os.scandir(directory) as scanner:
                return sorted(scanner, key=lambda item: item.name)
        except OSError as exc:
            self.stats.read_errors += 1
            logger.debug("cannot scan %s: %s", directory, exc)
            return []

    def _may_follow(self, path: str) -> bool:
        """True when this symlink may be followed under the configured budget."""
        if self.limits.max_symlink_follow <= 0:
            return False
        if self._symlinks_followed >= self.limits.max_symlink_follow:
            return False
        if not self._is_inside(path):
            self.stats.unsafe_paths += 1
            logger.warning("refusing symlink that escapes the repository root: %s", path)
            return False
        self._symlinks_followed += 1
        return True

    def _is_inside(self, path: str) -> bool:
        """True when ``path`` resolves under the (pre-resolved) repository root."""
        try:
            real = _normcase(os.path.realpath(path))
        except (OSError, ValueError):  # pragma: no cover - platform dependent
            return False
        root = _normcase(self._real_root)
        if real == root:
            return True
        prefix = root if root.endswith(os.sep) else root + os.sep
        return real.startswith(prefix)

    def _relative_path(self, absolute: str) -> str:
        """Return the repository-relative POSIX path for ``absolute``."""
        try:
            relative = os.path.relpath(absolute, str(self.root))
        except ValueError:  # pragma: no cover - different drive on Windows
            relative = absolute
        return normalize_path(relative)

    def _build_file(self, entry: os.DirEntry[str], depth: int) -> DiscoveredFile | None:
        """Turn a directory entry into a :class:`DiscoveredFile`, or ``None`` if skipped."""
        try:
            is_symlink = entry.is_symlink()
            if not is_symlink and not entry.is_file(follow_symlinks=False):
                return None
        except OSError:
            self.stats.read_errors += 1
            return None

        relative = self._relative_path(entry.path)
        if depth + 1 > self.limits.max_path_depth:
            self.stats.too_deep += 1
            self.stats.note_skip(relative)
            return None

        if self.apply_index_filter and not should_index(relative):
            self.stats.note_skip(relative)
            return None

        language = detect_language(relative)
        if (
            self.limits.allowed_languages is not None
            and language not in self.limits.allowed_languages
        ):
            self.stats.note_skip(relative)
            return None

        try:
            # A symlink only reaches this point when `_may_follow` cleared it, in which
            # case the target's size is the one that matters.
            size = entry.stat(follow_symlinks=is_symlink).st_size
        except OSError:
            self.stats.read_errors += 1
            self.stats.note_skip(relative)
            return None

        if size > self.limits.max_file_size_bytes:
            self.stats.oversized += 1
            self.stats.note_skip(relative)
            logger.debug("skipping oversized file %s (%d bytes)", relative, size)
            return None

        # Defence in depth: even with symlink following disabled, confirm the real path
        # is inside the root before anything opens the file.
        if not self._is_inside(entry.path):
            self.stats.unsafe_paths += 1
            self.stats.note_skip(relative)
            logger.warning("refusing path that escapes the repository root: %s", relative)
            return None

        digest = ""
        if self.compute_hash:
            hashed = self._hash_file(entry.path)
            if hashed is None:
                self.stats.note_skip(relative)
                return None
            digest, lines = hashed
            self.stats.bytes_read += size
            self.stats.total_loc += lines

        return DiscoveredFile(
            path=relative,
            absolute_path=entry.path,
            language=language,
            size_bytes=size,
            content_hash=digest,
            is_test=is_test_path(relative),
            is_generated=is_generated_path(relative),
            is_vendored=is_vendored_path(relative),
        )

    def _hash_file(self, path: str) -> tuple[str, int] | None:
        """Stream ``path`` once, returning ``(sha256_hex, physical_line_count)``.

        Returns ``None`` when the file cannot be read; a single unreadable file must never
        abort a repository scan.
        """
        digest = hashlib.sha256()
        lines = 0
        last_byte = b""
        try:
            with open(path, "rb") as handle:
                while True:
                    chunk = handle.read(HASH_CHUNK_BYTES)
                    if not chunk:
                        break
                    digest.update(chunk)
                    lines += chunk.count(b"\n")
                    last_byte = chunk[-1:]
        except OSError as exc:
            self.stats.read_errors += 1
            logger.debug("cannot read %s: %s", path, exc)
            return None
        if last_byte and last_byte != b"\n":
            lines += 1  # trailing line without a newline terminator
        return digest.hexdigest(), lines
