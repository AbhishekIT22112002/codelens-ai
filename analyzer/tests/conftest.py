"""Shared pytest fixtures for the CodeLens analyzer test suite.

Three things are set up here:

1. **The fixture repository is data, not tests.** ``tests/fixtures/sample_repo`` contains
   ``test_*.py`` and ``*.test.tsx`` files on purpose — they are golden inputs for the
   test-linking tests. ``collect_ignore_glob`` keeps pytest from collecting them, and
   nothing in that tree is ever imported or executed.
2. **One repository analysis per session.** ``analyze_repository`` walks, parses, resolves
   and builds a graph; doing that once and sharing the immutable result keeps the suite
   fast. Tests must treat the shared ``RepositoryAnalysis`` as read-only.
3. **No network.** Outbound TCP to anything but loopback raises, so a regression that
   makes the analyzer reach out fails loudly here instead of in CI.
"""

from __future__ import annotations

import socket
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from codelens_analyzer.models import ParsedFile, RepositoryAnalysis

#: The fixture repository holds files that *look* like tests to pytest. Keep it out of
#: collection; `_getconftest_pathlist` resolves this against this file's directory.
collect_ignore_glob = ["fixtures/*"]

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0", ""})


class NetworkAccessBlocked(RuntimeError):
    """Raised when a test attempts an outbound connection to a non-loopback address."""


# ---------------------------------------------------------------------------
# Environment guards
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any outbound TCP connection that is not to loopback.

    The analyzer is a parse-only engine: it must never fetch a package index, a grammar or
    a vulnerability feed during analysis. Loopback stays open so a test may still spin up
    a local server if it ever needs one.
    """
    original = socket.socket.connect

    def guarded(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else address
        if isinstance(host, str) and host not in _LOOPBACK_HOSTS:
            raise NetworkAccessBlocked(f"outbound connection to {host!r} blocked in tests")
        return original(self, address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded, raising=True)


# ---------------------------------------------------------------------------
# Paths and raw fixture sources
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    """Absolute path of ``analyzer/tests/fixtures``."""
    return Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="session")
def sample_repo(fixtures_dir: Path) -> Path:
    """Absolute path of the golden fixture repository."""
    root = fixtures_dir / "sample_repo"
    assert root.is_dir(), f"missing fixture repository at {root}"
    return root


@pytest.fixture(scope="session")
def read_bytes(sample_repo: Path) -> Callable[[str], bytes]:
    """Return a reader mapping a repo-relative POSIX path to that file's raw bytes."""

    def _read(relative_path: str) -> bytes:
        return (sample_repo / relative_path).read_bytes()

    return _read


@pytest.fixture(scope="session")
def read_text(sample_repo: Path) -> Callable[[str], str | None]:
    """Return a ``source_lookup`` for the chunker: path -> decoded text or ``None``."""

    def _read(relative_path: str) -> str | None:
        candidate = sample_repo / relative_path
        if not candidate.is_file():
            return None
        return candidate.read_text(encoding="utf-8")

    return _read


# ---------------------------------------------------------------------------
# Grammar availability
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def tree_sitter_available() -> bool:
    """True when the tree-sitter runtime and every pinned grammar loaded."""
    from codelens_analyzer.parsers.base import has_tree_sitter, missing_grammars

    return has_tree_sitter() and not missing_grammars()


@pytest.fixture()
def require_tree_sitter(tree_sitter_available: bool) -> None:
    """Skip the calling test when tree-sitter or one of its grammars is missing."""
    if not tree_sitter_available:
        from codelens_analyzer.parsers.base import missing_grammars

        pytest.skip(f"tree-sitter grammars unavailable: {missing_grammars() or 'runtime missing'}")


# ---------------------------------------------------------------------------
# Parsed fixture repository (shared, read-only)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def analysis(sample_repo: Path) -> RepositoryAnalysis:
    """Analyse the fixture repository once and share the result.

    Imported lazily so a collection-time import error in one analyzer submodule cannot
    take down tests that do not need the full pipeline.
    """
    from codelens_analyzer.api import analyze_repository

    return analyze_repository(sample_repo)


@pytest.fixture(scope="session")
def parsed_files(analysis: RepositoryAnalysis) -> dict[str, ParsedFile]:
    """The fixture repository's parse results, keyed by repo-relative POSIX path."""
    return {parsed.path: parsed for parsed in analysis.files}


@pytest.fixture(scope="session")
def graph(analysis: RepositoryAnalysis) -> Any:
    """The dependency graph built from the fixture repository."""
    if analysis.graph is None:
        pytest.skip("graph construction unavailable (networkx missing?)")
    return analysis.graph


@pytest.fixture(scope="session")
def python_files(parsed_files: dict[str, ParsedFile]) -> dict[str, ParsedFile]:
    """Only the Python parse results of the fixture repository."""
    return {path: parsed for path, parsed in parsed_files.items() if parsed.language == "python"}


@pytest.fixture(scope="session")
def ts_files(parsed_files: dict[str, ParsedFile]) -> dict[str, ParsedFile]:
    """Only the TypeScript/TSX parse results of the fixture repository."""
    return {
        path: parsed
        for path, parsed in parsed_files.items()
        if parsed.language in ("typescript", "tsx")
    }


# ---------------------------------------------------------------------------
# Scratch repositories
# ---------------------------------------------------------------------------


@pytest.fixture()
def tiny_repo(tmp_path: Path) -> Path:
    """A two-file throwaway repository for walk/limit tests."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "core.py").write_text(
        '"""Core."""\n\n\ndef greet(name: str) -> str:\n    """Greet."""\n    return name\n',
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text("# tiny\n", encoding="utf-8")
    return tmp_path


@pytest.fixture()
def symlink_support(tmp_path: Path) -> Iterator[None]:
    """Skip the calling test when this platform/user cannot create symlinks."""
    probe_target = tmp_path / "_probe_target"
    probe_target.mkdir()
    probe_link = tmp_path / "_probe_link"
    try:
        probe_link.symlink_to(probe_target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # Windows without developer mode
        pytest.skip(f"symlinks unavailable on this platform: {exc}")
    else:
        probe_link.unlink()
    finally:
        probe_target.rmdir()
    yield


def pytest_report_header(config: pytest.Config) -> list[str]:
    """Report the interpreter and grammar availability at the top of the run."""
    from codelens_analyzer.parsers.base import has_tree_sitter, missing_grammars

    version = ".".join(str(part) for part in sys.version_info[:3])
    if not has_tree_sitter():
        grammars = "tree-sitter runtime missing"
    else:
        missing = missing_grammars()
        grammars = "all grammars loaded" if not missing else f"missing grammars: {missing}"
    return [f"codelens-analyzer: python {version}, {grammars}"]
