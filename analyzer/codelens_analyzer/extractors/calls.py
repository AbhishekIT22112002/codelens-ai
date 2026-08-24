from __future__ import annotations

# Call-site post-processing for the CodeLens analyzer.
#
# Parsers record every call they see; this module turns that raw stream into something the
# resolver and the graph builder can work with:
#
#   * `call_key` produces the stable identity of a call site. Its format is shared with
#     `resolver.call_resolver`, so a resolution computed in one pass can be looked up in
#     another (and cached between commits) without re-walking the AST.
#   * `filter_noise` drops the calls that would otherwise dominate the graph — language
#     builtins, one-character helpers and self-recursion — because an edge to `len()` tells
#     the risk engine nothing while an edge to `DraftService.calculate` tells it everything.
#
# Everything operates on `ParsedFile` / `ParsedCall`; no tree-sitter node ever reaches here.
import logging
from collections import Counter
from collections.abc import Iterable

from ..models import ParsedCall, ParsedFile
from .symbols import language_family

logger = logging.getLogger(__name__)

__all__ = [
    "MODULE_SCOPE",
    "call_counts",
    "call_key",
    "callee_tail",
    "filter_noise",
    "group_calls_by_enclosing",
    "is_noise_callee",
    "normalize_calls",
]

#: Enclosing-scope placeholder used in :func:`call_key` for module-level call sites.
#: The call resolver builds the same key, so this string must not change.
MODULE_SCOPE = "<module>"

#: Receivers that denote the current object rather than an imported module.
_SELF_RECEIVERS: frozenset[str] = frozenset({"self", "cls", "this", "super"})

_PYTHON_BUILTINS: frozenset[str] = frozenset(
    {
        "abs",
        "all",
        "any",
        "ascii",
        "bin",
        "bool",
        "breakpoint",
        "bytearray",
        "bytes",
        "callable",
        "chr",
        "classmethod",
        "compile",
        "complex",
        "delattr",
        "dict",
        "dir",
        "divmod",
        "enumerate",
        "eval",
        "exec",
        "filter",
        "float",
        "format",
        "frozenset",
        "getattr",
        "globals",
        "hasattr",
        "hash",
        "help",
        "hex",
        "id",
        "input",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "locals",
        "map",
        "max",
        "memoryview",
        "min",
        "next",
        "object",
        "oct",
        "open",
        "ord",
        "pow",
        "print",
        "property",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "setattr",
        "slice",
        "sorted",
        "staticmethod",
        "str",
        "sum",
        "super",
        "tuple",
        "type",
        "vars",
        "zip",
    }
)

_JS_GLOBALS: frozenset[str] = frozenset(
    {
        "Array",
        "Boolean",
        "Date",
        "Error",
        "Map",
        "Number",
        "Object",
        "Promise",
        "Proxy",
        "RangeError",
        "Reflect",
        "RegExp",
        "Set",
        "String",
        "Symbol",
        "TypeError",
        "WeakMap",
        "WeakSet",
        "alert",
        "clearInterval",
        "clearTimeout",
        "decodeURI",
        "decodeURIComponent",
        "encodeURI",
        "encodeURIComponent",
        "isFinite",
        "isNaN",
        "parseFloat",
        "parseInt",
        "queueMicrotask",
        "require",
        "setInterval",
        "setTimeout",
        "structuredClone",
        "String.raw",
        "console.debug",
        "console.error",
        "console.info",
        "console.log",
        "console.table",
        "console.warn",
        "JSON.parse",
        "JSON.stringify",
        "Object.assign",
        "Object.entries",
        "Object.freeze",
        "Object.keys",
        "Object.values",
        "Promise.all",
        "Promise.allSettled",
        "Promise.race",
        "Promise.reject",
        "Promise.resolve",
        "Array.from",
        "Array.isArray",
        "Number.parseFloat",
        "Number.parseInt",
    }
)

#: Ubiquitous methods that are dropped only when the parser flagged the call as a method
#: call, so a user-defined free function named ``map`` still produces an edge.
_JS_NOISE_METHODS: frozenset[str] = frozenset(
    {
        "apply",
        "at",
        "bind",
        "call",
        "catch",
        "charAt",
        "concat",
        "endsWith",
        "entries",
        "every",
        "fill",
        "filter",
        "finally",
        "find",
        "findIndex",
        "flat",
        "flatMap",
        "forEach",
        "includes",
        "indexOf",
        "join",
        "keys",
        "lastIndexOf",
        "map",
        "match",
        "padEnd",
        "padStart",
        "pop",
        "push",
        "reduce",
        "replace",
        "replaceAll",
        "reverse",
        "shift",
        "slice",
        "some",
        "sort",
        "splice",
        "split",
        "startsWith",
        "substring",
        "then",
        "toFixed",
        "toLowerCase",
        "toString",
        "toUpperCase",
        "trim",
        "unshift",
        "valueOf",
    }
)

_PYTHON_NOISE_METHODS: frozenset[str] = frozenset(
    {
        "append",
        "copy",
        "count",
        "encode",
        "decode",
        "extend",
        "format",
        "get",
        "index",
        "items",
        "join",
        "keys",
        "lower",
        "pop",
        "remove",
        "replace",
        "rstrip",
        "split",
        "startswith",
        "endswith",
        "strip",
        "update",
        "upper",
        "values",
        "lstrip",
    }
)


def callee_tail(callee: str) -> str:
    """Return the final segment of a possibly dotted callee.

    ``"service.calculate"`` -> ``"calculate"``; ``"calculate"`` -> ``"calculate"``.
    """
    text = (callee or "").strip()
    if not text:
        return ""
    return text.rsplit(".", 1)[-1]


def call_key(from_path: str, call: ParsedCall) -> str:
    """Return the stable identity of a call site.

    The format is fixed and shared with ``resolver.call_resolver``::

        "{from_path}::{enclosing_qualified_name or '<module>'}::{callee}::{line}"

    Args:
        from_path: Repository-relative path of the file containing the call. Passed
            through verbatim so both sides of the resolver agree byte for byte.
        call: The call site.

    Returns:
        The call key.
    """
    enclosing = call.enclosing_qualified_name or MODULE_SCOPE
    return f"{from_path}::{enclosing}::{call.callee}::{call.line}"


def group_calls_by_enclosing(parsed: ParsedFile) -> dict[str | None, list[ParsedCall]]:
    """Group a file's calls by the symbol that contains them.

    Args:
        parsed: The parsed file.

    Returns:
        ``{enclosing_qualified_name: [calls]}`` with ``None`` collecting module-level
        calls. Each list is ordered by line then callee.
    """
    grouped: dict[str | None, list[ParsedCall]] = {}
    for call in parsed.calls or ():
        if call is None:
            continue
        grouped.setdefault(call.enclosing_qualified_name, []).append(call)
    for calls in grouped.values():
        calls.sort(key=lambda item: (item.line, item.callee))
    return grouped


def call_counts(files: Iterable[ParsedFile]) -> Counter:
    """Count how often each callee is invoked across a set of files.

    Useful for ranking hot targets and for spotting the ubiquitous helpers whose blast
    radius makes a change risky.

    Args:
        files: Parsed files to scan.

    Returns:
        A :class:`collections.Counter` keyed by the textual callee (``"service.calculate"``
        stays distinct from ``"calculate"`` because the resolver treats them differently).
    """
    counts: Counter = Counter()
    for parsed in files or ():
        if parsed is None:
            continue
        for call in parsed.calls or ():
            if call is None:
                continue
            callee = (call.callee or "").strip()
            if callee:
                counts[callee] += 1
    return counts


def is_noise_callee(callee: str, language: str, *, is_method: bool = False) -> bool:
    """True when a callee is a language builtin or a ubiquitous method.

    Args:
        callee: The textual callee, dotted or bare.
        language: Analyzer language value of the calling file.
        is_method: Whether the parser flagged the call as a method call. Ubiquitous method
            names (``map``, ``push``, ``get`` ...) are only treated as noise for method
            calls, so a module-level function called ``map`` still yields an edge.

    Returns:
        True when the call should be dropped from the graph.
    """
    text = (callee or "").strip()
    if not text:
        return True
    tail = callee_tail(text)
    family = language_family(language)

    if family == "python":
        if text in _PYTHON_BUILTINS:
            return True
        return is_method and tail in _PYTHON_NOISE_METHODS

    if family == "js":
        if text in _JS_GLOBALS or tail in _JS_GLOBALS:
            return True
        if text.startswith(("console.", "JSON.", "Math.", "Object.", "Array.", "Promise.")):
            return True
        return is_method and tail in _JS_NOISE_METHODS

    return False


def _is_self_recursive(call: ParsedCall) -> bool:
    """True when a call targets the symbol it appears in."""
    enclosing = (call.enclosing_qualified_name or "").strip()
    if not enclosing:
        return False
    receiver = (call.receiver or "").strip()
    if receiver and receiver not in _SELF_RECEIVERS:
        return False
    own_name = enclosing.rsplit(".", 1)[-1]
    return callee_tail(call.callee) == own_name


def filter_noise(
    calls: Iterable[ParsedCall],
    *,
    language: str,
    min_length: int = 2,
    drop_builtins: bool = True,
    drop_recursion: bool = True,
) -> list[ParsedCall]:
    """Drop the call sites that add no signal to the dependency graph.

    Removed: empty callees, single-character callees (minified or loop-variable noise),
    language builtins and ubiquitous methods, and self-recursive calls (which would become
    self-loops and inflate every centrality metric).

    Args:
        calls: The call sites to filter.
        language: Analyzer language value of the file the calls came from.
        min_length: Shortest callee tail that is kept.
        drop_builtins: Apply :func:`is_noise_callee`.
        drop_recursion: Drop calls from a symbol to itself.

    Returns:
        The surviving calls, in input order.
    """
    kept: list[ParsedCall] = []
    for call in calls or ():
        if call is None:
            continue
        callee = (call.callee or "").strip()
        if not callee:
            continue
        if len(callee_tail(callee)) < max(1, min_length):
            continue
        if drop_builtins and is_noise_callee(callee, language, is_method=bool(call.is_method)):
            continue
        if drop_recursion and _is_self_recursive(call):
            continue
        kept.append(call)
    return kept


def normalize_calls(parsed: ParsedFile) -> list[ParsedCall]:
    """Clean up, de-duplicate and order the call sites of a parsed file, in place.

    Callee and receiver text is whitespace-trimmed, empty callees are dropped, identical
    call sites (same callee, receiver, enclosing symbol and line) collapse to one, and the
    result is ordered by position. Noise filtering is *not* applied here — the graph
    builder decides that, since the assistant and the AI context builder want the raw list.

    Args:
        parsed: The file to normalise. ``parsed.calls`` is replaced with the result.

    Returns:
        The normalised call list.
    """
    normalized: list[ParsedCall] = []
    seen: set[tuple[str, str, str, int]] = set()

    for call in parsed.calls or ():
        if call is None:
            continue
        callee = (call.callee or "").strip()
        if not callee:
            continue
        call.callee = callee
        call.receiver = (call.receiver or "").strip() or None
        enclosing = (call.enclosing_qualified_name or "").strip()
        call.enclosing_qualified_name = enclosing or None
        call.line = max(0, int(call.line or 0))
        call.argument_count = max(0, int(call.argument_count or 0))

        key = (callee, call.receiver or "", enclosing, call.line)
        if key in seen:
            continue
        seen.add(key)
        normalized.append(call)

    normalized.sort(key=lambda item: (item.line, item.callee))
    parsed.calls = normalized
    return normalized
