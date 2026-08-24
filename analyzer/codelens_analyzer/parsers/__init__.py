from __future__ import annotations

# Tree-sitter parsing layer of the CodeLens analyzer.
#
# Everything a language parser or an extractor needs is re-exported here, so downstream
# modules import from one place:
#
#     from codelens_analyzer.parsers import get_parser, node_span, walk
#
#     parser = get_parser("python")
#     output = parser.parse_detailed(source, "app/services/draft.py")
#     for node in walk(output.root, skip_types=frozenset({"function_definition"})):
#         ...
#
# Importing this package is cheap: no grammar is loaded and no concrete parser module is
# imported until :func:`get_parser` is first called for that language.
from .base import (
    MAX_PARSE_ERRORS,
    MAX_SOURCE_BYTES,
    TS_LANGUAGE_NAMES,
    LanguageParser,
    ParseOutput,
    ancestors,
    children_of_type,
    clear_caches,
    field,
    first_child_of_type,
    get_ts_language,
    get_ts_parser,
    has_tree_sitter,
    missing_grammars,
    named_children,
    node_span,
    node_text,
    run_query,
    walk,
)
from .registry import (
    SUPPORTED_LANGUAGES,
    clear_parser_cache,
    get_parser,
    parse_source,
    register_parser,
    supported_languages,
)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "MAX_PARSE_ERRORS",
    "MAX_SOURCE_BYTES",
    "SUPPORTED_LANGUAGES",
    "TS_LANGUAGE_NAMES",
    "LanguageParser",
    "ParseOutput",
    "ancestors",
    "children_of_type",
    "clear_caches",
    "clear_parser_cache",
    "field",
    "first_child_of_type",
    "get_parser",
    "get_ts_language",
    "get_ts_parser",
    "has_tree_sitter",
    "missing_grammars",
    "named_children",
    "node_span",
    "node_text",
    "parse_source",
    "register_parser",
    "run_query",
    "supported_languages",
    "walk",
]
