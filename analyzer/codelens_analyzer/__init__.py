from __future__ import annotations

# CodeLens analyzer — standalone code intelligence engine.
#
# The package parses a repository with tree-sitter, extracts symbols, imports, calls,
# inheritance and HTTP endpoints, resolves them into a dependency graph, and computes
# complexity / coupling metrics. It has no dependency on the CodeLens backend (`app.*`)
# and can be used on its own from any Python program.
#
# This module re-exports the dependency-free foundations (`models`, `languages`); the
# parse/analyze facade is appended in the clearly marked section at the bottom.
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
    "path_parts",
    "should_index",
]

# ===========================================================================
# ANALYSIS FACADE — TO BE ADDED BY A LATER AGENT. DO NOT REMOVE THIS MARKER.
# ===========================================================================
#
# Append the top-level convenience API from build-contract section 10 below, importing
# the parser/graph subpackages *lazily inside the functions* so that importing
# `codelens_analyzer` stays cheap and never fails when tree-sitter grammars or networkx
# are unavailable:
#
#     def parse_source(source: bytes, path: str, language: str | None = None) -> ParsedFile
#     def parse_file(path: Path, root: Path) -> ParsedFile | None
#     def analyze_repository(root: Path, paths: list[str] | None = None) -> RepositoryAnalysis
#
# Then extend `__all__` above with:
#     "analyze_repository", "build_graph", "parse_file", "parse_source"
#
# ===========================================================================
