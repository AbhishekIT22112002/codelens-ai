"""What a pull request actually changed -- at the level of declarations, not lines.

A reviewer does not think in hunks. They think "``calculate_draft`` grew a required
parameter", "``LegacyClient`` was deleted", "these three functions had their bodies
rewritten". Turning a unified diff into those statements is this module's whole job, and it
is what every downstream stage consumes: the impact traversal needs the changed *symbols*,
the risk engine needs the breaking ones, the static-analysis filter needs the changed
*lines*, and the AI context builder needs the head parses.

Three decisions shape the implementation:

**Diff against the merge base, not the base branch tip.** ``git diff base..head`` also
shows every commit the base branch gained after the branch was cut, attributing other
people's work to this pull request. :func:`codelens_analyzer.git.diff.compute_diff_base`
resolves ``merge-base(base, head)`` -- exactly what GitHub renders as "Files changed".

**Re-parse only what changed (ADR-0016).** The baseline index already holds parses for the
whole repository. :func:`codelens_analyzer.api.analyze_changed` reuses them verbatim and
reads only the diff's non-deleted files off disk, so a four-file pull request in a
four-thousand-file repository costs four files of parsing.

**Renames and deletions are first-class.** A renamed file is read from its *old* path on
the base side and its *new* path on the head side, and a symbol that disappears from one
file and reappears in another with an identical body fingerprint is reported as ``moved``,
not as a breaking removal. Getting this wrong turns every file split into a page of false
"breaking change" findings, which is precisely the noise ADR-0009 exists to prevent.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from app.core.errors import PermanentError, TransientError
from app.core.logging import get_logger
from app.models.enums import ChangeType
from app.services.analysis.ingestion import repo_limits
from app.services.analysis.signals import SignatureChange
from codelens_analyzer import analyze_changed, is_test_path, normalize_path
from codelens_analyzer.git.diff import SymbolChange, compute_diff_base, diff as git_diff
from codelens_analyzer.git.repo import GitError, GitRepo
from codelens_analyzer.models import DiffResult, ParsedFile

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from collections.abc import Mapping

    from codelens_analyzer.security.limits import RepoLimits

__all__ = [
    "BREAKING_CHANGE_KINDS",
    "MAX_DIFF_FILES",
    "DiffAnalysis",
    "analyse_diff",
    "changed_symbol_map",
    "compute_raw_diff",
]

logger = get_logger(__name__)

#: Hard cap on the files one diff may report. A 3 000-file pull request is a branch
#: merge, not a review: the diff is truncated and the analysis proceeds on what it has,
#: because refusing outright would leave the check run stuck forever.
MAX_DIFF_FILES = 3000

#: Symbol change kinds that can break a caller and therefore feed the breaking-change
#: rules. ``body_changed`` is deliberately absent: rewriting an implementation behind an
#: unchanged signature breaks nobody's build.
BREAKING_CHANGE_KINDS: frozenset[str] = frozenset({"removed", "signature_changed"})

#: ``SymbolChange.change_kind`` -> ``app.models.enums.ChangeType``. ``signature_changed``,
#: ``body_changed`` and ``moved`` all describe an existing declaration, so they all map to
#: ``MODIFIED``; only ``moved`` across files is reported as ``RENAMED``.
_CHANGE_TYPES: dict[str, ChangeType] = {
    "added": ChangeType.ADDED,
    "removed": ChangeType.DELETED,
    "signature_changed": ChangeType.MODIFIED,
    "body_changed": ChangeType.MODIFIED,
    "moved": ChangeType.RENAMED,
}


# ======================================================================================
# Result
# ======================================================================================


@dataclass(slots=True)
class DiffAnalysis:
    """Everything one pull-request diff tells us, before any graph or tool is consulted.

    Attributes:
        diff: The raw two-commit diff, taken against the merge base.
        changed_files: Head-revision paths of every non-deleted file the diff touched --
            the paths static analysis is scoped to.
        changed_symbols: One :class:`~codelens_analyzer.git.diff.SymbolChange` per affected
            declaration, classified as added / removed / signature_changed / body_changed /
            moved.
        head_files: The head revision's complete parse map (reused baseline entries plus
            freshly parsed changed files), keyed by repository-relative path.
        changed_lines: ``path -> added line numbers`` on the head side. Static-analysis
            findings and inline review comments are both filtered through this.
        test_files_changed: Changed paths that are test files.
        signature_changes: The caller-visible contract changes, ready for the signals
            bundle. Caller counts are filled in later, once the graph has been traversed.
        deleted_public_symbols: Qualified names of exported declarations this pull request
            removed outright.
        base_sha: The revision the diff was actually taken *from* (the merge base).
        head_sha: The revision the diff was taken *to*.
        truncated: True when :data:`MAX_DIFF_FILES` cut the file list short.
    """

    diff: DiffResult
    changed_files: list[str] = field(default_factory=list)
    changed_symbols: list[SymbolChange] = field(default_factory=list)
    head_files: dict[str, ParsedFile] = field(default_factory=dict)
    changed_lines: dict[str, set[int]] = field(default_factory=dict)
    test_files_changed: list[str] = field(default_factory=list)
    signature_changes: list[SignatureChange] = field(default_factory=list)
    deleted_public_symbols: list[str] = field(default_factory=list)
    base_sha: str = ""
    head_sha: str = ""
    truncated: bool = False

    @property
    def additions(self) -> int:
        """Lines this pull request added."""
        return int(self.diff.additions)

    @property
    def deletions(self) -> int:
        """Lines this pull request removed."""
        return int(self.diff.deletions)

    @property
    def changed_node_ids(self) -> list[str]:
        """Graph node ids of every changed declaration, de-duplicated, in diff order.

        These are the seeds of the impact traversal: ``"{file_path}::{qualified_name}"``,
        the identity ``codelens_analyzer`` and ``SymbolRepo.id_map`` both speak.
        """
        seen: dict[str, None] = {}
        for change in self.changed_symbols:
            if change.change_kind == "removed":
                # A removed declaration has no node at head; its dependents are found from
                # the *baseline* snapshot instead, by `deleted_symbol_findings`.
                continue
            seen.setdefault(change.node_id, None)
        return list(seen)

    @property
    def deleted_files(self) -> list[str]:
        """Base-revision paths of the files this pull request deleted."""
        return [f.path for f in self.diff.files if f.change_type == "deleted"]

    def change_type_for(self, change: SymbolChange) -> ChangeType:
        """Map one symbol change onto an ``app.models.enums.ChangeType`` value."""
        return _CHANGE_TYPES.get(change.change_kind, ChangeType.MODIFIED)

    def to_summary(self) -> dict[str, int]:
        """Return the counters stored on ``pr_analyses`` and rendered in the check run."""
        return {
            "files_changed": len(self.diff.files),
            "additions": self.additions,
            "deletions": self.deletions,
            "symbols_changed": len(self.changed_symbols),
            "test_files_changed": len(self.test_files_changed),
            "signature_changes": len(self.signature_changes),
            "deleted_public_symbols": len(self.deleted_public_symbols),
        }


# ======================================================================================
# Analysis
# ======================================================================================


def _changed_lines(diff_result: DiffResult) -> dict[str, set[int]]:
    """Return ``path -> added line numbers`` for every non-deleted, non-binary file.

    Only *added* lines: a removed line has no location at head, so nothing can be reported
    against it and no review comment can be anchored to it.
    """
    lines: dict[str, set[int]] = {}
    for file_diff in diff_result.files:
        if file_diff.is_binary or file_diff.change_type == "deleted":
            continue
        path = normalize_path(file_diff.path)
        if not path:
            continue
        if file_diff.added_lines:
            lines[path] = set(file_diff.added_lines)
        else:
            # A pure rename or mode change has no added lines; record the file so the
            # symbol lookup still considers it, without pinning it to a bogus line.
            lines.setdefault(path, set())
    return lines


def _is_test_file(path: str, head_files: Mapping[str, ParsedFile]) -> bool:
    """Decide whether a changed path is test code.

    Prefers the parser's own verdict (which knows about ``describe``/``it`` blocks and
    pytest conventions) and falls back to the path heuristic for files that were not
    parsed -- a changed ``conftest.py`` still counts as touching tests.
    """
    parsed = head_files.get(path)
    if parsed is not None:
        return bool(parsed.is_test)
    return bool(is_test_path(path))


def _signature_changes(changes: list[SymbolChange]) -> list[SignatureChange]:
    """Project the caller-visible contract changes onto the signals shape."""
    return [
        SignatureChange.from_symbol_change(change)
        for change in changes
        if change.change_kind == "signature_changed"
    ]


def _deleted_public_symbols(changes: list[SymbolChange]) -> list[str]:
    """Qualified names of exported declarations the pull request removed.

    ``SymbolChange.is_breaking`` is already gated on export visibility by
    :func:`codelens_analyzer.git.diff.classify_change` -- a removed private helper breaks
    nobody -- so a removal that is flagged breaking is exactly a removed *public* symbol.
    """
    seen: dict[str, None] = {}
    for change in changes:
        if change.change_kind == "removed" and change.is_breaking and change.qualified_name:
            seen.setdefault(change.qualified_name, None)
    return list(seen)


def compute_raw_diff(
    repo: GitRepo,
    base_sha: str,
    head_sha: str,
    *,
    merge_base: bool = True,
    max_files: int = MAX_DIFF_FILES,
) -> DiffResult:
    """Run the two-commit git diff, resolving the merge base first.

    Split out of :func:`analyse_diff` because the *paths* a diff touches are knowable long
    before its declarations are: the orchestrator needs them to fetch exactly those files'
    baseline parses, and would otherwise have to diff twice.

    Args:
        repo: An open clone with both revisions available locally.
        base_sha: The pull request's base commit.
        head_sha: The pull request's head commit.
        merge_base: Diff against ``merge-base(base, head)`` rather than ``base`` directly.
        max_files: Cap on the diff's file list.

    Returns:
        The :class:`~codelens_analyzer.models.DiffResult`.

    Raises:
        TransientError: git could not produce the diff -- a torn clone, a killed process, a
            commit that vanished between the fetch and the diff.
    """
    base = str(base_sha or "").strip()
    head = str(head_sha or "").strip()
    try:
        diff_from = compute_diff_base(repo, base, head, merge_base=merge_base) if base else base
        return git_diff(repo, diff_from or base, head, merge_base=False, max_files=max_files)
    except GitError as exc:
        raise TransientError(
            f"could not diff {base[:12] or '(empty)'}..{head[:12]}: {exc}",
            code="diff_failed",
        ) from None


def analyse_diff(
    repo: GitRepo,
    base_sha: str,
    head_sha: str,
    *,
    base_files: Mapping[str, ParsedFile] | None = None,
    root: Path | str | None = None,
    limits: RepoLimits | None = None,
    merge_base: bool = True,
    max_files: int = MAX_DIFF_FILES,
    diff_result: DiffResult | None = None,
) -> DiffAnalysis:
    """Compute the declaration-level analysis of one pull request's diff.

    Args:
        repo: An open clone with both revisions available locally (see
            :func:`app.services.analysis.ingestion.clone_or_fetch`, which guarantees that).
        base_sha: The pull request's base commit.
        head_sha: The pull request's head commit -- the revision ``root`` is checked out at.
        base_files: The baseline index's parses, keyed by repository-relative path
            (``{f.path: f for f in analysis.files}``). Omitted or empty means there is no
            baseline, so every declaration in a changed file is reported as *added*; the
            analysis still completes, it just cannot tell a rewrite from a new file.
        root: Checkout of the head revision. Defaults to ``repo.path``.
        limits: Per-file safety ceilings; :func:`repo_limits` when omitted.
        merge_base: Diff against ``merge-base(base, head)`` rather than ``base`` directly.
            Leave this on unless you genuinely want a two-dot comparison.
        max_files: Cap on the diff's file list; a bigger diff is truncated and flagged.
        diff_result: A diff already computed by :func:`compute_raw_diff`. Supplying it skips
            the three git reads, which is how the orchestrator learns the changed paths --
            so it can fetch exactly those files' baseline parses -- without diffing twice.

    Returns:
        A fully populated :class:`DiffAnalysis`.

    Raises:
        PermanentError: ``head_sha`` is empty, or ``root`` is not a directory. Neither is
            fixed by retrying.
        TransientError: git could not produce the diff -- a torn clone, a killed process, a
            commit that vanished between the fetch and the diff.
    """
    head = str(head_sha or "").strip()
    if not head:
        raise PermanentError("a head commit sha is required to diff", code="invalid_commit_sha")
    checkout = Path(root) if root is not None else repo.path
    if not checkout.is_dir():
        raise PermanentError(
            f"head checkout is not a directory: {checkout}", code="invalid_checkout"
        )

    resolved_diff = diff_result or compute_raw_diff(
        repo,
        base_sha,
        head,
        merge_base=merge_base,
        max_files=max_files,
    )

    truncated = len(resolved_diff.files) >= max_files
    if truncated:
        logger.warning(
            "diff.truncated",
            base_sha=resolved_diff.base_sha[:12],
            head_sha=head[:12],
            files=len(resolved_diff.files),
            cap=max_files,
        )

    baseline = dict(base_files or {})
    head_files, changed_symbols = analyze_changed(
        checkout,
        baseline,
        resolved_diff,
        limits=limits or repo_limits(),
    )

    changed_lines = _changed_lines(resolved_diff)
    changed_files = sorted(changed_lines)
    analysis = DiffAnalysis(
        diff=resolved_diff,
        changed_files=changed_files,
        changed_symbols=changed_symbols,
        head_files=head_files,
        changed_lines=changed_lines,
        test_files_changed=[path for path in changed_files if _is_test_file(path, head_files)],
        signature_changes=_signature_changes(changed_symbols),
        deleted_public_symbols=_deleted_public_symbols(changed_symbols),
        base_sha=resolved_diff.base_sha,
        head_sha=head,
        truncated=truncated,
    )
    logger.info(
        "diff.analysed",
        base_sha=analysis.base_sha[:12],
        head_sha=head[:12],
        baseline_files=len(baseline),
        **analysis.to_summary(),
    )
    return analysis


def changed_symbol_map(analysis: DiffAnalysis) -> dict[str, SymbolChange]:
    """Index the changed declarations by graph node id.

    The join key between the diff and everything the database knows: the impact traversal
    and the metrics lookup both come back keyed by ``"{file_path}::{qualified_name}"``, and
    this is how a caller gets from one of those back to *how* the declaration changed.

    Args:
        analysis: The diff analysis to index.

    Returns:
        ``{node_id: SymbolChange}``. When a declaration appears twice (a TypeScript
        overload set), the first classification wins -- they share a node id, so a caller
        asking "how did this change?" is better served by an answer than by a collision.
    """
    indexed: dict[str, SymbolChange] = {}
    for change in analysis.changed_symbols:
        indexed.setdefault(change.node_id, change)
    return indexed
