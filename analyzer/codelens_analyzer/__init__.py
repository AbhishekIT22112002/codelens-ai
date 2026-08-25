from __future__ import annotations

# CodeLens analyzer — standalone code intelligence engine.
#
# The package parses a repository with tree-sitter, extracts symbols, imports, calls,
# inheritance and HTTP endpoints, resolves them into a dependency graph, and computes
# complexity / coupling metrics. It has no dependency on the CodeLens backend (`app.*`)
# and can be used on its own from any Python program.
#
# This module re-exports the dependency-free foundations (`models`, `languages`) eagerly
# and the parse/analyze facade lazily: the wrappers at the bottom import
# `codelens_analyzer.api` on first call, so `import codelens_analyzer` costs nothing more
# than the two standard-library modules above and cannot fail because a tree-sitter
# grammar wheel or networkx is missing from the environment.
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .languages import (
    CONFIG_EXTENSIONS,
    CONFIG_FILENAMES,
    DEFAULT_IGNORE_DIRS,
    DEFAULT_IGNORE_GLOBS,
    DOCUMENTATION_EXTENSIONS,
    DOCUMENTATION_STEMS,
    INDEXABLE_LANGUAGES,
    LANGUAGE_EXTENSIONS,
    PARSEABLE_LANGUAGES,
    SPECIAL_FILENAMES,
    TEST_FRAMEWORK_HINTS,
    detect_language,
    is_config_path,
    is_documentation_path,
    is_generated_path,
    is_test_path,
    is_vendored_path,
    normalize_path,
    path_parts,
    should_index,
)
from .models import (
    FILE_NODE_PREFIX,
    NODE_ID_SEPARATOR,
    DiffResult,
    DiscoveredFile,
    FileDiff,
    IndexStats,
    LocCounts,
    ParsedCall,
    ParsedEndpoint,
    ParsedFile,
    ParsedImport,
    ParsedInheritance,
    ParsedSymbol,
    RepositoryAnalysis,
    Resolution,
    SourceSpan,
    SymbolMetrics,
    TestLink,
    content_hash,
    file_node_id,
    node_id,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from .graph.model import DependencyGraph

logger = logging.getLogger(__name__)

__version__ = "0.1.0"

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "CONFIG_EXTENSIONS",
    "CONFIG_FILENAMES",
    "DEFAULT_IGNORE_DIRS",
    "DEFAULT_IGNORE_GLOBS",
    "DOCUMENTATION_EXTENSIONS",
    "DOCUMENTATION_STEMS",
    "FILE_NODE_PREFIX",
    "INDEXABLE_LANGUAGES",
    "LANGUAGE_EXTENSIONS",
    "NODE_ID_SEPARATOR",
    "PARSEABLE_LANGUAGES",
    "SPECIAL_FILENAMES",
    "TEST_FRAMEWORK_HINTS",
    "DiffResult",
    "DiscoveredFile",
    "FileDiff",
    "IndexStats",
    "LocCounts",
    "ParsedCall",
    "ParsedEndpoint",
    "ParsedFile",
    "ParsedImport",
    "ParsedInheritance",
    "ParsedSymbol",
    "RepositoryAnalysis",
    "Resolution",
    "SourceSpan",
    "SymbolMetrics",
    "TestLink",
    "__version__",
    "analyze_repository",
    "build_graph",
    "content_hash",
    "detect_language",
    "file_node_id",
    "is_config_path",
    "is_documentation_path",
    "is_generated_path",
    "is_test_path",
    "is_vendored_path",
    "node_id",
    "normalize_path",
    "parse_file",
    "parse_source",
    "path_parts",
    "should_index",
]

# ===========================================================================
# ANALYSIS FACADE — DO NOT REMOVE THIS MARKER.
# ===========================================================================
#
# The top-level convenience API from build-contract section 10. Every function below
# imports its implementation *inside the call*, for two reasons:
#
#   * `import codelens_analyzer` stays a two-module import. The parsers pull in
#     tree-sitter and the grammar wheels; the graph subpackage pulls in networkx. A
#     process that only wants `detect_language` or the dataclasses should pay for none of
#     it.
#   * A missing optional dependency becomes a *call-site* problem instead of an
#     import-time crash. `codelens_analyzer` must import cleanly on an incomplete install
#     so that health checks, migrations and the API layer keep working.
#
# The full engine — `analyze_changed`, `chunk_repository`, `graph_from_analysis` and the
# stage/tuning constants — lives in `codelens_analyzer.api`; the three facade names below
# are also reachable from this package via `__getattr__`.
# ===========================================================================

#: Facade names served lazily from :mod:`codelens_analyzer.api` by :func:`__getattr__`.
_LAZY_API_NAMES = frozenset({"analyze_changed", "chunk_repository", "graph_from_analysis"})


def parse_source(source: bytes, path: str, language: str | None = None) -> ParsedFile:
    """Parse one in-memory source buffer.

    See :func:`codelens_analyzer.api.parse_source`. Returns a
    :class:`~codelens_analyzer.models.ParsedFile` even for a language with no parser (the
    result then carries a ``parse_errors`` entry and no symbols) and never raises.
    """
    from .api import parse_source as _parse_source

    return _parse_source(source, path, language)


def parse_file(path: Path, root: Path) -> ParsedFile | None:
    """Read and parse one file from a checkout, or return ``None``.

    See :func:`codelens_analyzer.api.parse_file`. ``None`` means the file is outside
    ``root``, unreadable, or written in a language this analyzer has no parser for.
    """
    from .api import parse_file as _parse_file

    return _parse_file(path, root)


def analyze_repository(
    root: Path, paths: list[str] | None = None, **options: Any
) -> RepositoryAnalysis:
    """Analyse a repository working tree end to end.

    Args:
        root: Path of the checkout to analyse.
        paths: Optional repository-relative paths to restrict parsing to.
        **options: Forwarded verbatim to :func:`codelens_analyzer.api.analyze_repository`
            — ``limits``, ``compute_metrics``, ``detect_endpoints``, ``link_tests``,
            ``build_graph``, ``max_workers`` and ``progress``.

    Returns:
        A :class:`~codelens_analyzer.models.RepositoryAnalysis`. Never raises because of a
        bad file or a missing optional dependency; both are reported in ``errors``.
    """
    from .api import analyze_repository as _analyze_repository

    return _analyze_repository(root, paths=paths, **options)


def build_graph(
    files: list[ParsedFile],
    resolutions: dict[str, Resolution] | None = None,
    *,
    include_file_nodes: bool = True,
) -> DependencyGraph:
    """Build a dependency graph from parse results.

    See :func:`codelens_analyzer.graph.builder.build_graph`. Edges point from the
    dependent to the dependency (caller -> callee, importer -> imported, subclass ->
    superclass), so "what breaks if I change this" is a reverse traversal.
    """
    from .graph.builder import build_graph as _build_graph

    return _build_graph(files, resolutions, include_file_nodes=include_file_nodes)


def __getattr__(name: str) -> Any:
    """Serve the remaining facade names from :mod:`codelens_analyzer.api` on first use.

    Only the names in :data:`_LAZY_API_NAMES` are forwarded, so a typo still raises
    ``AttributeError`` instead of triggering an unrelated import.
    """
    if name in _LAZY_API_NAMES:
        from . import api

        return getattr(api, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
