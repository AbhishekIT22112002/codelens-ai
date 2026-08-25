from __future__ import annotations

# Post-parse extraction layer of the CodeLens analyzer.
#
# A `LanguageParser` reports what it literally saw in one syntax tree. The extractors in
# this subpackage turn that raw material into the normalised, cross-file facts the resolver
# and the graph builder consume:
#
#   symbols.py    canonical qualified names, normalised signatures, body fingerprints
#   imports.py    one `ImportSpec` per imported name, plus external-dependency counting
#   calls.py      de-duplicated call sites with the language noise (builtins, `console.log`)
#                 filtered out
#   endpoints.py  HTTP routes for fastapi / flask / django-urls / express / nestjs /
#                 next-app-router
#   tests.py      test-case detection and `TESTS` link inference with a confidence
#
# Everything here is pure standard library: no tree-sitter, no networkx, no `app.*`. The
# extractors work on `ParsedFile` objects, which means they also run against parses
# restored from the database, not just freshly parsed trees.
#
# Naming caveat: `normalize_path` re-exported here is `endpoints.normalize_path`, which
# normalises an **HTTP route path** (`"users//{id}/"` -> `"/users/{id}"`). The repository
# path normaliser is `codelens_analyzer.languages.normalize_path` — they are different
# functions with the same name, so import the one you mean from its own module when both
# are in play.
from .calls import (
    MODULE_SCOPE,
    call_counts,
    call_key,
    callee_tail,
    filter_noise,
    group_calls_by_enclosing,
    is_noise_callee,
    normalize_calls,
)
from .endpoints import (
    ANY_METHOD,
    FRAMEWORK_DJANGO,
    FRAMEWORK_EXPRESS,
    FRAMEWORK_FASTAPI,
    FRAMEWORK_FLASK,
    FRAMEWORK_NESTJS,
    FRAMEWORK_NEXT,
    HTTP_METHODS,
    WEBSOCKET_METHOD,
    detect_endpoints,
    endpoint_key,
    join_paths,
    normalize_path,
)
from .imports import (
    NODE_BUILTIN_MODULES,
    ImportSpec,
    expand_imports,
    external_dependencies,
    imported_name_map,
    is_relative_specifier,
    normalize_imports,
    package_name,
)
from .symbols import (
    MAX_SIGNATURE_CHARS,
    body_fingerprint,
    is_public_name,
    language_family,
    module_path_for,
    normalize_signature,
    normalize_symbols,
    parameter_name,
    public_api_symbols,
    qualified_name,
    signature_fingerprint,
    strip_comments_and_strings,
    symbol_lookup_key,
)
from .tests import (
    CONFIDENCE_CALLS,
    CONFIDENCE_IMPORTS,
    CONFIDENCE_MIRROR,
    CONFIDENCE_NAMING,
    coverage_by_symbol,
    detect_test_symbols,
    is_test_case,
    link_tests_to_targets,
    test_framework_of,
    untested_symbols,
)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "ANY_METHOD",
    "CONFIDENCE_CALLS",
    "CONFIDENCE_IMPORTS",
    "CONFIDENCE_MIRROR",
    "CONFIDENCE_NAMING",
    "FRAMEWORK_DJANGO",
    "FRAMEWORK_EXPRESS",
    "FRAMEWORK_FASTAPI",
    "FRAMEWORK_FLASK",
    "FRAMEWORK_NESTJS",
    "FRAMEWORK_NEXT",
    "HTTP_METHODS",
    "MAX_SIGNATURE_CHARS",
    "MODULE_SCOPE",
    "NODE_BUILTIN_MODULES",
    "WEBSOCKET_METHOD",
    "ImportSpec",
    "body_fingerprint",
    "call_counts",
    "call_key",
    "callee_tail",
    "coverage_by_symbol",
    "detect_endpoints",
    "detect_test_symbols",
    "endpoint_key",
    "expand_imports",
    "external_dependencies",
    "filter_noise",
    "group_calls_by_enclosing",
    "imported_name_map",
    "is_noise_callee",
    "is_public_name",
    "is_relative_specifier",
    "is_test_case",
    "join_paths",
    "language_family",
    "link_tests_to_targets",
    "module_path_for",
    "normalize_calls",
    "normalize_imports",
    "normalize_path",
    "normalize_signature",
    "normalize_symbols",
    "package_name",
    "parameter_name",
    "public_api_symbols",
    "qualified_name",
    "signature_fingerprint",
    "strip_comments_and_strings",
    "symbol_lookup_key",
    "test_framework_of",
    "untested_symbols",
]
