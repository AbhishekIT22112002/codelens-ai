"""Tests for :mod:`codelens_analyzer.security` — repository limits, SafeWalk, redaction.

The headline case is the symlink escape: a repository is untrusted input, and a
``ln -s /etc repo/escape`` must never make the indexer read outside the clone.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from codelens_analyzer.security.limits import (
    RepoLimits,
    RepoTooLargeError,
    SafeWalk,
    TooManyFilesError,
    UnsafePathError,
    check_file,
    check_repo_size,
    detect_archive_bomb,
    is_safe_path,
    scan_tree,
    total_size,
)
from codelens_analyzer.security.redaction import redact_secrets


# ---------------------------------------------------------------------------
# Policy
# ---------------------------------------------------------------------------


def test_repo_limits_unit_conversion() -> None:
    """Megabyte/kilobyte policy fields convert to bytes."""
    limits = RepoLimits(max_repo_size_mb=2, max_file_size_kb=64)
    assert limits.max_repo_size_bytes == 2 * 1024 * 1024
    assert limits.max_file_size_bytes == 64 * 1024
    assert RepoLimits(max_repo_size_mb=-5).max_repo_size_bytes == 0


# ---------------------------------------------------------------------------
# Path containment
# ---------------------------------------------------------------------------


def test_is_safe_path_accepts_children_and_the_root(tiny_repo: Path) -> None:
    """The root itself and any real descendant are inside."""
    assert is_safe_path(tiny_repo, tiny_repo) is True
    assert is_safe_path(tiny_repo, tiny_repo / "pkg" / "core.py") is True


def test_is_safe_path_rejects_traversal(tiny_repo: Path) -> None:
    """`..` segments are collapsed before the containment test."""
    assert is_safe_path(tiny_repo, tiny_repo / ".." / "elsewhere.py") is False
    assert is_safe_path(tiny_repo / "pkg", tiny_repo / "README.md") is False


def test_is_safe_path_rejects_symlink_escape(tmp_path: Path, symlink_support: None) -> None:
    """A link inside the root that resolves outside it is refused."""
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.txt"
    secret.write_text("token\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    link = repo / "leak.txt"
    link.symlink_to(secret)

    assert is_safe_path(repo, link) is False


# ---------------------------------------------------------------------------
# Single-file checks
# ---------------------------------------------------------------------------


def test_check_file_accepts_a_normal_file(tiny_repo: Path) -> None:
    """A small file inside the root passes."""
    check_file(tiny_repo / "pkg" / "core.py", RepoLimits(), root=tiny_repo)


def test_check_file_rejects_oversized(tiny_repo: Path) -> None:
    """A file above the per-file ceiling raises."""
    big = tiny_repo / "big.py"
    big.write_text("x = 1\n" * 5000, encoding="utf-8")
    with pytest.raises(RepoTooLargeError):
        check_file(big, RepoLimits(max_file_size_kb=1))


def test_check_file_rejects_symlinks(tmp_path: Path, symlink_support: None) -> None:
    """Symlinks are refused while `max_symlink_follow` is 0."""
    target = tmp_path / "target.py"
    target.write_text("x = 1\n", encoding="utf-8")
    link = tmp_path / "link.py"
    link.symlink_to(target)
    with pytest.raises(UnsafePathError):
        check_file(link, RepoLimits())


def test_check_file_rejects_paths_outside_the_root(tmp_path: Path, tiny_repo: Path) -> None:
    """A file outside the declared root is refused even when it exists."""
    outsider = tmp_path.parent / "outsider.py"
    with pytest.raises(UnsafePathError):
        check_file(outsider, RepoLimits(), root=tiny_repo)


# ---------------------------------------------------------------------------
# Tree measurement
# ---------------------------------------------------------------------------


def test_scan_tree_counts_files_and_bytes(tiny_repo: Path) -> None:
    """`scan_tree` reports the file count, byte total and depth of a tree."""
    stats = scan_tree(tiny_repo)
    assert stats.files == 3
    assert stats.directories == 1
    assert stats.bytes_total == total_size(tiny_repo)
    assert stats.bytes_total > 0
    assert stats.max_depth >= 1
    assert stats.aborted is False


def test_scan_tree_does_not_follow_symlinks(tmp_path: Path, symlink_support: None) -> None:
    """A directory symlink is counted once and never traversed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    for index in range(5):
        (outside / f"f{index}.py").write_text("x = 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "escape").symlink_to(outside, target_is_directory=True)

    stats = scan_tree(repo)
    assert stats.files == 1
    assert stats.symlinks == 1


def test_check_repo_size_passes_and_fails(tiny_repo: Path) -> None:
    """The budget check accepts a small repo and rejects a zeroed budget."""
    check_repo_size(tiny_repo, RepoLimits())

    with pytest.raises(RepoTooLargeError):
        check_repo_size(tiny_repo, RepoLimits(max_repo_size_mb=0))

    with pytest.raises(TooManyFilesError):
        check_repo_size(tiny_repo, RepoLimits(max_files=1))


def test_check_repo_size_rejects_a_missing_root(tmp_path: Path) -> None:
    """A root that is not a directory raises rather than returning silently."""
    with pytest.raises(UnsafePathError):
        check_repo_size(tmp_path / "does-not-exist", RepoLimits())


def test_detect_archive_bomb(tiny_repo: Path) -> None:
    """A normal tree is not a bomb; an impossible budget trips the heuristics."""
    assert detect_archive_bomb(tiny_repo, RepoLimits()) is False
    assert detect_archive_bomb(tiny_repo, RepoLimits(max_files=0)) is True
    assert detect_archive_bomb(tiny_repo / "nope", RepoLimits()) is False


# ---------------------------------------------------------------------------
# SafeWalk
# ---------------------------------------------------------------------------


def test_safe_walk_discovers_the_fixture_repository(sample_repo: Path) -> None:
    """The walker finds exactly the fixture repository's indexable files."""
    walker = SafeWalk(sample_repo, RepoLimits())
    discovered = {found.path for found in walker}
    assert discovered == {
        "README.md",
        "pyapp/__init__.py",
        "pyapp/api/__init__.py",
        "pyapp/api/routes.py",
        "pyapp/models/__init__.py",
        "pyapp/models/base.py",
        "pyapp/models/draft.py",
        "pyapp/services/__init__.py",
        "pyapp/services/draft_service.py",
        "pyapp/services/notifier.py",
        "tests/__init__.py",
        "tests/test_draft_service.py",
        "webapp/package.json",
        "webapp/src/__tests__/DraftCard.test.tsx",
        "webapp/src/components/DraftCard.tsx",
        "webapp/src/components/DraftList.tsx",
        "webapp/src/server/routes.ts",
        "webapp/src/services/apiClient.ts",
        "webapp/src/services/draftService.ts",
    }
    assert walker.stats.files_yielded == len(discovered)


def test_safe_walk_classifies_discovered_files(sample_repo: Path) -> None:
    """Language, test-ness and a streamed content hash arrive with each file."""
    by_path = {found.path: found for found in SafeWalk(sample_repo, RepoLimits())}

    service = by_path["pyapp/services/draft_service.py"]
    assert service.language == "python"
    assert service.is_test is False
    assert service.is_vendored is False
    expected = hashlib.sha256((sample_repo / service.path).read_bytes()).hexdigest()
    assert service.content_hash == expected
    assert service.size_bytes == (sample_repo / service.path).stat().st_size

    assert by_path["tests/test_draft_service.py"].is_test is True
    assert by_path["webapp/src/__tests__/DraftCard.test.tsx"].is_test is True
    assert by_path["webapp/src/components/DraftCard.tsx"].language == "tsx"
    assert by_path["webapp/package.json"].language == "json"


def test_safe_walk_skips_ignored_directories(tiny_repo: Path) -> None:
    """`node_modules`, `.git` and friends are never descended into."""
    for name in ("node_modules", ".git", "__pycache__", "dist"):
        directory = tiny_repo / name
        directory.mkdir()
        (directory / "junk.py").write_text("x = 1\n", encoding="utf-8")

    walker = SafeWalk(tiny_repo, RepoLimits())
    discovered = {found.path for found in walker}
    assert discovered == {"README.md", "pkg/__init__.py", "pkg/core.py"}
    assert walker.stats.dirs_skipped >= 4


def test_safe_walk_refuses_a_symlink_escape(tmp_path: Path, symlink_support: None) -> None:
    """A symlink pointing outside the repository never contributes files."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("PASSWORD = 'hunter2'\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (repo / "escape").symlink_to(outside, target_is_directory=True)

    walker = SafeWalk(repo, RepoLimits())
    discovered = {found.path for found in walker}
    assert discovered == {"main.py"}
    assert walker.stats.symlinks_skipped == 1
    assert all("secret" not in path for path in discovered)


def test_safe_walk_refuses_a_path_that_resolves_outside_the_root(
    tiny_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The containment check refuses an escaping path on every platform.

    Windows without developer mode cannot create the symlink the sibling test needs, so
    the same guard is driven here by making one real file *resolve* outside the root —
    exactly what a junction, a bind mount or a hostile link would look like to the walker.
    """
    import os.path as os_path

    escaping = str(tiny_repo / "pkg" / "core.py")
    real_realpath = os_path.realpath

    def fake_realpath(path: str, *args: object, **kwargs: object) -> str:
        if str(path) == escaping:
            return str(tiny_repo.parent / "elsewhere" / "core.py")
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os_path, "realpath", fake_realpath)

    walker = SafeWalk(tiny_repo, RepoLimits())
    discovered = {found.path for found in walker}
    assert "pkg/core.py" not in discovered
    assert walker.stats.unsafe_paths == 1
    assert "pkg/core.py" in walker.stats.skipped_paths


def test_safe_walk_refuses_escape_even_when_following_is_enabled(
    tmp_path: Path, symlink_support: None
) -> None:
    """Raising `max_symlink_follow` still does not allow leaving the root."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("PASSWORD = 'hunter2'\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "escape").symlink_to(outside, target_is_directory=True)

    walker = SafeWalk(repo, RepoLimits(max_symlink_follow=5))
    discovered = {found.path for found in walker}
    assert discovered == {"main.py"}
    assert walker.stats.unsafe_paths >= 1


def test_safe_walk_may_follow_an_internal_symlink(tmp_path: Path, symlink_support: None) -> None:
    """A link that stays inside the root is followed once the budget allows it."""
    repo = tmp_path / "repo"
    (repo / "real").mkdir(parents=True)
    (repo / "real" / "mod.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "alias").symlink_to(repo / "real", target_is_directory=True)

    strict = {found.path for found in SafeWalk(repo, RepoLimits())}
    assert strict == {"real/mod.py"}

    permissive = {found.path for found in SafeWalk(repo, RepoLimits(max_symlink_follow=1))}
    assert permissive == {"real/mod.py", "alias/mod.py"}


def test_safe_walk_enforces_the_file_limit(tiny_repo: Path) -> None:
    """The file-count ceiling raises, or stops the walk when raising is disabled."""
    with pytest.raises(TooManyFilesError):
        list(SafeWalk(tiny_repo, RepoLimits(max_files=1)))

    walker = SafeWalk(tiny_repo, RepoLimits(max_files=1), raise_on_limit=False)
    assert len(list(walker)) == 1


def test_safe_walk_skips_oversized_files(tiny_repo: Path) -> None:
    """A file above the per-file ceiling is skipped and counted."""
    (tiny_repo / "huge.py").write_text("x = 1\n" * 5000, encoding="utf-8")
    walker = SafeWalk(tiny_repo, RepoLimits(max_file_size_kb=1))
    discovered = {found.path for found in walker}
    assert "huge.py" not in discovered
    assert walker.stats.oversized == 1
    assert "huge.py" in walker.stats.skipped_paths


def test_safe_walk_can_restrict_languages(sample_repo: Path) -> None:
    """`allowed_languages` narrows discovery without touching the rest of the policy."""
    limits = RepoLimits(allowed_languages=frozenset({"python"}))
    discovered = {found.path for found in SafeWalk(sample_repo, limits)}
    assert discovered
    assert all(path.endswith(".py") for path in discovered)


def test_safe_walk_rejects_a_missing_root(tmp_path: Path) -> None:
    """Walking something that is not a directory raises immediately."""
    with pytest.raises(UnsafePathError):
        list(SafeWalk(tmp_path / "nope", RepoLimits()))


def test_walk_stats_caps_remembered_skips(tiny_repo: Path) -> None:
    """Skipped-path diagnostics are bounded so a hostile tree cannot exhaust memory."""
    junk = tiny_repo / "assets"
    junk.mkdir()
    for index in range(150):
        (junk / f"image{index}.png").write_bytes(b"\x89PNG\r\n")

    walker = SafeWalk(tiny_repo, RepoLimits())
    list(walker)
    assert walker.stats.files_skipped >= 150
    assert len(walker.stats.skipped_paths) == 100


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_redact_secrets_masks_credentials() -> None:
    """Obvious credentials are masked before anything is logged or sent to an LLM."""
    text = 'api_key = "sk-abcdefghijklmnopqrstuvwxyz0123456789"'
    redacted = redact_secrets(text)
    assert "sk-abcdefghijklmnopqrstuvwxyz0123456789" not in redacted
    assert redact_secrets("just some code") == "just some code"
