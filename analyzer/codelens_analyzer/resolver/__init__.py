from __future__ import annotations

# Symbol, import and call resolution — the layer that turns textual references into
# graph edges.
#
# Typical use, after the parsers have produced `list[ParsedFile]`:
#
#     from codelens_analyzer.resolver import CallResolver, ImportResolver, SymbolIndex
#
#     index = SymbolIndex(parsed_files)
#     imports = ImportResolver.from_repository(root, [f.path for f in all_paths])
#     calls = CallResolver(index, imports, {f.path: f for f in parsed_files})
#     resolutions, stats = calls.resolve_all()
#     logger.info("resolution rate %.1f%%", stats.resolution_rate * 100)
#
# Every resolution carries a confidence and the strategy that produced it, both taken
# from the auditable tables `IMPORT_STRATEGY_CONFIDENCE` and `STRATEGY_CONFIDENCE`, so a
# low-confidence edge can always be traced back to the rule that created it.
#
# The subpackage is pure standard library: it needs neither tree-sitter nor networkx, and
# it never executes analysed repository code.
from .call_resolver import (
    AMBIGUOUS_PREFIX,
    MAX_AMBIGUOUS_CANDIDATES,
    STRATEGY_ALIASES,
    STRATEGY_CONFIDENCE,
    CallResolver,
    ResolverStats,
    canonical_strategy,
    format_ambiguous,
    parse_ambiguous,
    strategy_key,
)
from .import_resolver import (
    CONVENTIONAL_ALIAS_ROOTS,
    IMPORT_STRATEGY_CONFIDENCE,
    JS_EXTENSION_LADDER,
    PYTHON_MODULE_SUFFIXES,
    ImportResolver,
    build_file_import_graph,
    load_python_package_roots,
    load_tsconfig_paths,
)
from .symbol_index import (
    CALLABLE_SYMBOL_TYPES,
    CLASS_LIKE_SYMBOL_TYPES,
    VALUE_SYMBOL_TYPES,
    SymbolIndex,
    bare_name,
    parent_scope,
)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "AMBIGUOUS_PREFIX",
    "CALLABLE_SYMBOL_TYPES",
    "CLASS_LIKE_SYMBOL_TYPES",
    "CONVENTIONAL_ALIAS_ROOTS",
    "IMPORT_STRATEGY_CONFIDENCE",
    "JS_EXTENSION_LADDER",
    "MAX_AMBIGUOUS_CANDIDATES",
    "PYTHON_MODULE_SUFFIXES",
    "STRATEGY_ALIASES",
    "STRATEGY_CONFIDENCE",
    "VALUE_SYMBOL_TYPES",
    "CallResolver",
    "ImportResolver",
    "ResolverStats",
    "SymbolIndex",
    "bare_name",
    "build_file_import_graph",
    "canonical_strategy",
    "format_ambiguous",
    "load_python_package_roots",
    "load_tsconfig_paths",
    "parent_scope",
    "parse_ambiguous",
    "strategy_key",
]
