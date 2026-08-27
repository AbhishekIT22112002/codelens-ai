from __future__ import annotations

# Tree-sitter foundation for every CodeLens language parser.
#
# This module owns three concerns and nothing else:
#
#   1. Loading tree-sitter grammars behind a version-compatibility shim. The pinned
#      environment is tree-sitter 0.23.2 + tree-sitter-{python,javascript,typescript}
#      0.23.x, whose API is `Language(mod.language())`, `Parser(language)` and
#      `query.captures(node) -> dict[str, list[Node]]`. Older and newer shapes are
#      tolerated inside try/except so the analyzer keeps working across upgrades.
#   2. Small, allocation-cheap node helpers (`node_text`, `node_span`, `walk`, ...) that
#      every extractor shares, including the 0-based -> 1-based line conversion that the
#      database, GitHub review comments and the Monaco editor all depend on.
#   3. `LanguageParser`, the ABC that turns raw bytes into a `ParsedFile`. Subclasses only
#      implement `_extract`; file-level metadata, size guards, syntax-error reporting and
#      failure containment are handled here.
#
# Nothing in this module ever executes analysed code, and no failure mode raises: a
# missing grammar, an oversized file, a binary blob or a bug inside a subclass all degrade
# to a `ParsedFile` carrying `parse_errors`, because one bad file must never abort a
# repository scan.
import importlib
import logging
import threading
import traceback
from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache, lru_cache
from typing import Any, Final

from ..languages import is_test_path, normalize_path
from ..models import ParsedFile, SourceSpan, content_hash

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_PARSE_ERRORS",
    "MAX_SOURCE_BYTES",
    "TS_LANGUAGE_NAMES",
    "LanguageParser",
    "ParseOutput",
    "ancestors",
    "children_of_type",
    "clear_caches",
    "field",
    "first_child_of_type",
    "get_ts_language",
    "get_ts_parser",
    "has_tree_sitter",
    "missing_grammars",
    "named_children",
    "node_span",
    "node_text",
    "run_query",
    "walk",
]

#: Hard ceiling on the size of a file the parsers will hand to tree-sitter (2 MiB).
#: Anything larger is almost always generated, minified or vendored; parsing it wastes
#: worker time and can blow up memory on a shared runner.
MAX_SOURCE_BYTES = 2 * 1024 * 1024

#: Upper bound on how many entries a single ``ParsedFile.parse_errors`` list may collect.
MAX_PARSE_ERRORS = 20

#: Maximum characters kept from any single parse-error message.
_MAX_ERROR_CHARS = 500

#: How many ERROR/MISSING node positions are reported for a file with syntax errors.
_MAX_REPORTED_ERROR_NODES = 5

#: Analyzer language value -> tree-sitter grammar name.
#:
#: ``jsx`` is parsed by the plain JavaScript grammar (which accepts JSX syntax), while
#: TypeScript ships two distinct grammars because ``.tsx`` resolves ``<T>`` as JSX rather
#: than as a type assertion.
TS_LANGUAGE_NAMES: dict[str, str] = {
    "python": "python",
    "javascript": "javascript",
    "jsx": "javascript",
    "typescript": "typescript",
    "tsx": "tsx",
}

#: Grammar name -> (pip module, candidate factory attributes in preference order).
#:
#: ``tree_sitter_typescript`` exposes ``language_typescript()`` / ``language_tsx()`` and
#: deliberately has no plain ``language()``; the extra candidates are forward/backward
#: compatibility only.
_GRAMMAR_SPECS: dict[str, tuple[str, tuple[str, ...]]] = {
    "python": ("tree_sitter_python", ("language",)),
    "javascript": ("tree_sitter_javascript", ("language",)),
    "typescript": ("tree_sitter_typescript", ("language_typescript", "language")),
    "tsx": ("tree_sitter_typescript", ("language_tsx",)),
}

#: One-shot warning de-duplication so a missing grammar logs once per process, not once
#: per file in a 20 000 file repository.
_WARNED: set[str] = set()
_WARNED_LOCK = threading.Lock()

#: tree-sitter ``Parser`` objects are stateful; guard each cached parser with its own lock
#: so the FastAPI threadpool cannot interleave two ``parse()`` calls on one instance.
_PARSER_LOCKS: dict[str, threading.Lock] = {}
_PARSER_LOCKS_GUARD = threading.Lock()


# ---------------------------------------------------------------------------
# Internal utilities
# ---------------------------------------------------------------------------


def _warn_once(key: str, message: str) -> None:
    """Log ``message`` at WARNING level the first time ``key`` is seen."""
    with _WARNED_LOCK:
        if key in _WARNED:
            return
        _WARNED.add(key)
    logger.warning("%s", message)


#: Stack reserved for the thread tree-sitter parses on.
#:
#: tree-sitter walks the grammar recursively in C, so deeply nested source exhausts the
#: thread stack and kills the PROCESS with SIGSEGV. Not an exception that can be caught:
#: in a Celery prefork worker the child dies mid-job, and the job it was holding stays
#: locked until its lock TTL expires -- which looks to a user like indexing that hangs
#: for half an hour. A 20k-deep JavaScript array literal (a generated fixture, a bundled
#: data blob) is enough to trigger it, and 20k is not rare in `dist/` output.
#:
#: A thread's stack size is fixed when the thread is created, so the only way to survive
#: deeper input is to parse on a thread created with a bigger one. 256 MiB is ~32x the
#: usual 8 MiB default and costs nothing until touched: it is virtual address space the
#: kernel maps lazily.
_PARSE_STACK_BYTES: Final[int] = 256 * 1024 * 1024

#: Bracket nesting past which a file is refused before tree-sitter ever sees it.
#:
#: The bigger stack raises the ceiling, it does not remove it, and machine-generated
#: source has no upper bound. Hand-written code nests to maybe 30; 2000 is far above
#: anything a human writes and far below what 256 MiB survives, so this rejects only
#: input that was going to be useless to analyse anyway.
_MAX_NESTING_DEPTH: Final[int] = 2000


def _max_bracket_depth(data: bytes) -> int:
    """Deepest bracket nesting in ``data``.

    Deliberately crude: it ignores strings and comments, so a file full of unbalanced
    brackets inside string literals could read deeper than it truly nests. That is the
    safe direction to be wrong in -- the cost is skipping symbol extraction for one
    pathological file, against the cost of taking the worker down.
    """
    depth = 0
    deepest = 0
    for byte in data:
        if byte in _OPEN_BRACKETS:
            depth += 1
            if depth > deepest:
                deepest = depth
        elif byte in _CLOSE_BRACKETS and depth > 0:
            depth -= 1
    return deepest


_OPEN_BRACKETS: Final[frozenset[int]] = frozenset(b"([{")
_CLOSE_BRACKETS: Final[frozenset[int]] = frozenset(b")]}")


def _parse_on_deep_stack(parser: Any, data: bytes, grammar: str) -> Any:
    """Run ``parser.parse`` on a thread with :data:`_PARSE_STACK_BYTES` of stack.

    ``threading.stack_size`` is process-global and applies to threads created after it
    is set, so it is restored immediately after the thread is spawned -- otherwise every
    unrelated thread in the process would also reserve 256 MiB.

    One thread per file costs roughly 50 microseconds, which is invisible next to
    parsing, and keeps the lifetime of the big stack exactly as long as the parse.
    """
    outcome: list[Any] = []
    failure: list[BaseException] = []

    def run() -> None:
        try:
            with _parser_lock(grammar):
                outcome.append(parser.parse(data))
        except BaseException as exc:  # re-raised on the calling thread below
            failure.append(exc)

    try:
        previous = threading.stack_size(_PARSE_STACK_BYTES)
    except (ValueError, RuntimeError):
        # Platform refused the size. Parse inline rather than not at all; the depth
        # guard above is still in force.
        with _parser_lock(grammar):
            return parser.parse(data)

    try:
        thread = threading.Thread(target=run, name=f"ts-parse-{grammar}", daemon=True)
        thread.start()
    finally:
        threading.stack_size(previous)

    thread.join()

    if failure:
        raise failure[0]
    return outcome[0] if outcome else None


def _parser_lock(name: str) -> threading.Lock:
    """Return the per-grammar lock protecting the cached ``Parser`` instance."""
    with _PARSER_LOCKS_GUARD:
        lock = _PARSER_LOCKS.get(name)
        if lock is None:
            lock = threading.Lock()
            _PARSER_LOCKS[name] = lock
        return lock


def _exception_summary(exc: BaseException, prefix: str) -> str:
    """Render a compact one-line summary of ``exc`` including its innermost frame."""
    location = ""
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        last = frames[-1]
        filename = last.filename.replace("\\", "/").rsplit("/", 1)[-1]
        location = f" at {filename}:{last.lineno} in {last.name}()"
    detail = str(exc).strip().splitlines()
    message = detail[0] if detail else exc.__class__.__name__
    return f"{prefix}: {type(exc).__name__}: {message}{location}"[:_MAX_ERROR_CHARS]


def _as_bytes(source: Any) -> bytes:
    """Coerce parser input to ``bytes``.

    Callers are expected to pass raw bytes, but a ``str``, ``bytearray`` or ``memoryview``
    from a careless call site is converted rather than raising mid-scan.
    """
    if isinstance(source, bytes):
        return source
    if source is None:
        return b""
    if isinstance(source, str):
        return source.encode("utf-8", "replace")
    try:
        return bytes(source)
    except Exception:  # pragma: no cover - exotic buffer types
        logger.warning("unsupported source type %s; treating file as empty", type(source).__name__)
        return b""


def _add_error(target: list[str], message: str) -> None:
    """Append ``message`` to a ``parse_errors`` list, de-duplicated and length-capped."""
    trimmed = message[:_MAX_ERROR_CHARS]
    if trimmed in target:
        return
    if len(target) >= MAX_PARSE_ERRORS:
        return
    target.append(trimmed)


def _node_flag(node: Any, name: str) -> bool:
    """Read a boolean node attribute that may be a property (0.23) or a method (older)."""
    value = getattr(node, name, False)
    if callable(value):
        try:
            value = value()
        except Exception:
            return False
    return bool(value)


def _point(node: Any, attribute: str) -> tuple[int, int]:
    """Return ``(row, column)`` for ``node.start_point`` / ``node.end_point``."""
    raw = getattr(node, attribute, None)
    if raw is None:
        return (0, 0)
    row = getattr(raw, "row", None)
    column = getattr(raw, "column", None)
    if row is not None and column is not None:
        return (int(row), int(column))
    try:
        return (int(raw[0]), int(raw[1]))
    except (TypeError, IndexError, ValueError):
        return (0, 0)


# ---------------------------------------------------------------------------
# tree-sitter loading (version-compatibility shim)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _tree_sitter_module() -> Any | None:
    """Import and cache the ``tree_sitter`` runtime, or ``None`` when unavailable.

    Never inspects ``tree_sitter.__version__``: the pinned 0.23.2 wheel does not define
    it. Capability detection is done by trying the call shapes instead.
    """
    try:
        return importlib.import_module("tree_sitter")
    except Exception as exc:
        _warn_once(
            "runtime",
            f"tree-sitter runtime unavailable ({type(exc).__name__}: {exc}); "
            "parsing is disabled and files will be indexed without symbols",
        )
        return None


@lru_cache(maxsize=1)
def _query_cursor_class() -> Any | None:
    """Return ``tree_sitter.QueryCursor`` when the installed version provides it.

    It does not exist in 0.23.2 (queries expose ``captures()`` directly) but is the only
    way to run a query in 0.25+, so it is resolved lazily rather than imported.
    """
    module = _tree_sitter_module()
    if module is None:
        return None
    return getattr(module, "QueryCursor", None)


def _build_language(module: Any, raw: Any, name: str) -> Any | None:
    """Wrap a grammar pointer in a ``tree_sitter.Language`` across binding versions."""
    language_cls = getattr(module, "Language", None)
    if language_cls is None:
        return None
    if isinstance(raw, language_cls):
        return raw
    try:
        # tree-sitter >= 0.22: Language(pointer)
        return language_cls(raw)
    except TypeError:
        pass
    except Exception as exc:
        logger.debug("Language(%s) single-arg construction failed: %s", name, exc)
    try:
        # tree-sitter < 0.22: Language(pointer, name)
        return language_cls(raw, name)
    except Exception as exc:
        logger.debug("Language(%s) two-arg construction failed: %s", name, exc)
    return None


def _grammar_name(name: str) -> str:
    """Map an analyzer language value (or a grammar name) to a tree-sitter grammar name."""
    key = (name or "").strip().lower()
    return TS_LANGUAGE_NAMES.get(key, key)


@cache
def _load_language(grammar: str) -> Any | None:
    """Load one tree-sitter grammar by its canonical grammar name (cached)."""
    module = _tree_sitter_module()
    if module is None:
        return None

    spec = _GRAMMAR_SPECS.get(grammar)
    if spec is None:
        _warn_once(f"unknown:{grammar}", f"no tree-sitter grammar registered for '{grammar}'")
        return None

    package, factory_names = spec
    try:
        grammar_module = importlib.import_module(package)
    except Exception as exc:
        _warn_once(
            f"import:{package}",
            f"tree-sitter grammar package '{package}' is not importable "
            f"({type(exc).__name__}: {exc}); {grammar} files will be indexed without symbols",
        )
        return None

    for attribute in factory_names:
        factory = getattr(grammar_module, attribute, None)
        if not callable(factory):
            continue
        try:
            raw = factory()
        except Exception as exc:
            logger.debug("%s.%s() raised %s", package, attribute, exc)
            continue
        language = _build_language(module, raw, grammar)
        if language is not None:
            logger.debug("loaded tree-sitter grammar '%s' from %s.%s", grammar, package, attribute)
            return language

    _warn_once(
        f"factory:{grammar}",
        f"tree-sitter grammar '{grammar}' could not be built from '{package}' "
        f"(tried {', '.join(factory_names)}); {grammar} files will be indexed without symbols",
    )
    return None


@cache
def get_ts_language(name: str) -> Any | None:
    """Return the cached ``tree_sitter.Language`` for a grammar, or ``None``.

    Args:
        name: A grammar name (``"python"``, ``"javascript"``, ``"typescript"``, ``"tsx"``)
            or an analyzer language value (``"jsx"`` is accepted and mapped to
            ``"javascript"``).

    Returns:
        The loaded ``Language`` object, or ``None`` when the runtime or the grammar
        package is not installed. Aliases of the same grammar share one object. A missing
        grammar is logged once per process; callers must degrade gracefully, never raise.
    """
    return _load_language(_grammar_name(name))


@cache
def _load_parser(grammar: str) -> Any | None:
    """Build one tree-sitter ``Parser`` by canonical grammar name (cached)."""
    module = _tree_sitter_module()
    language = _load_language(grammar)
    if module is None or language is None:
        return None

    parser_cls = getattr(module, "Parser", None)
    if parser_cls is None:
        return None

    try:
        # tree-sitter >= 0.22: Parser(language)
        return parser_cls(language)
    except TypeError:
        pass
    except Exception as exc:
        logger.debug("Parser(language) construction failed for %s: %s", grammar, exc)

    try:
        parser = parser_cls()
    except Exception as exc:
        _warn_once(f"parser:{grammar}", f"could not instantiate tree-sitter Parser: {exc}")
        return None

    try:
        parser.language = language
        return parser
    except Exception as exc:
        logger.debug("parser.language assignment failed for %s: %s", grammar, exc)

    setter = getattr(parser, "set_language", None)
    if callable(setter):
        try:
            setter(language)
            return parser
        except Exception as exc:
            logger.debug("parser.set_language() failed for %s: %s", grammar, exc)

    _warn_once(f"bind:{grammar}", f"could not bind grammar '{grammar}' to a tree-sitter Parser")
    return None


@cache
def get_ts_parser(name: str) -> Any | None:
    """Return a cached ``tree_sitter.Parser`` bound to ``name``'s grammar, or ``None``.

    Args:
        name: A grammar name or an analyzer language value (see :func:`get_ts_language`).

    Returns:
        A ``Parser``, or ``None`` when the grammar is unavailable. The instance is shared
        process-wide — aliases of one grammar get the same object — so
        :meth:`LanguageParser.parse_detailed` serialises access with a per-grammar lock.
        Callers using it directly from several threads must do the same.
    """
    return _load_parser(_grammar_name(name))


def has_tree_sitter() -> bool:
    """True when the ``tree_sitter`` runtime is importable in this interpreter."""
    return _tree_sitter_module() is not None


def missing_grammars() -> list[str]:
    """Return the sorted grammar names that could not be loaded.

    An empty list means every supported language can be parsed. Used by health checks and
    by the indexer to record why a language produced no symbols.
    """
    if not has_tree_sitter():
        return sorted(set(TS_LANGUAGE_NAMES.values()))
    return sorted(
        grammar for grammar in set(TS_LANGUAGE_NAMES.values()) if get_ts_language(grammar) is None
    )


def clear_caches() -> None:
    """Drop every cached grammar, parser and compiled query.

    Intended for tests that monkeypatch the tree-sitter bindings; production code never
    needs it.
    """
    _tree_sitter_module.cache_clear()
    _query_cursor_class.cache_clear()
    _load_language.cache_clear()
    _load_parser.cache_clear()
    get_ts_language.cache_clear()
    get_ts_parser.cache_clear()
    _compile_query.cache_clear()
    with _WARNED_LOCK:
        _WARNED.clear()


# ---------------------------------------------------------------------------
# Node helpers
# ---------------------------------------------------------------------------


def node_text(node: Any, source: bytes) -> str:
    """Return the source text covered by ``node``, decoded defensively.

    Args:
        node: A tree-sitter ``Node`` (``None`` is tolerated and yields ``""``).
        source: The exact byte buffer the node's tree was parsed from.

    Returns:
        The node's text as ``str``; undecodable bytes become U+FFFD rather than raising.
    """
    if node is None:
        return ""
    raw = getattr(node, "text", None)
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    if isinstance(raw, str):
        return raw
    try:
        return source[node.start_byte : node.end_byte].decode("utf-8", "replace")
    except Exception:
        return ""


def node_span(node: Any) -> SourceSpan:
    """Convert a tree-sitter node's extent into a :class:`SourceSpan`.

    tree-sitter reports 0-based rows; the returned span uses **1-based inclusive** lines,
    which is the convention used by the ``symbols`` table, GitHub review comments and the
    Monaco editor. Byte offsets are passed through unchanged (0-based, end exclusive).
    """
    if node is None:
        return SourceSpan(start_line=1, end_line=1, start_byte=0, end_byte=0)
    start_row, _ = _point(node, "start_point")
    end_row, _ = _point(node, "end_point")
    start_line = start_row + 1
    end_line = max(start_line, end_row + 1)
    start_byte = int(getattr(node, "start_byte", 0) or 0)
    end_byte = int(getattr(node, "end_byte", start_byte) or start_byte)
    return SourceSpan(
        start_line=start_line,
        end_line=end_line,
        start_byte=start_byte,
        end_byte=max(start_byte, end_byte),
    )


def _walk_with_cursor(cursor: Any, skip_types: frozenset[str] | None) -> Iterator[Any]:
    """Pre-order traversal driven by a ``TreeCursor`` (no per-node Python allocation)."""
    depth = 0
    while True:
        node = cursor.node
        if node is None:
            return
        yield node
        prune = skip_types is not None and depth > 0 and node.type in skip_types
        if not prune and cursor.goto_first_child():
            depth += 1
            continue
        while True:
            if depth == 0:
                return
            if cursor.goto_next_sibling():
                break
            if not cursor.goto_parent():
                return
            depth -= 1


def _walk_with_stack(node: Any, skip_types: frozenset[str] | None) -> Iterator[Any]:
    """Pre-order traversal using an explicit stack (fallback when no cursor exists)."""
    stack: list[tuple[Any, int]] = [(node, 0)]
    while stack:
        current, depth = stack.pop()
        yield current
        if skip_types and depth > 0 and current.type in skip_types:
            continue
        children = getattr(current, "children", None) or ()
        for child in reversed(list(children)):
            stack.append((child, depth + 1))


def walk(node: Any, *, skip_types: frozenset[str] | None = None) -> Iterator[Any]:
    """Iterate over ``node`` and all of its descendants in pre-order.

    The traversal is iterative — deeply nested minified sources would blow the Python
    recursion limit — and uses a ``TreeCursor`` when the bindings provide one.

    Args:
        node: Subtree root; it is always yielded first.
        skip_types: Node types whose *subtrees* are pruned. The root is never pruned, so
            ``walk(func_node, skip_types=frozenset({"function_definition"}))`` yields the
            function itself plus everything except the bodies of nested functions.

    Yields:
        Every visited node, including anonymous (unnamed) ones.
    """
    if node is None:
        return
    cursor = None
    cursor_factory = getattr(node, "walk", None)
    if callable(cursor_factory):
        try:
            cursor = cursor_factory()
        except Exception as exc:
            logger.debug("TreeCursor unavailable, using stack traversal: %s", exc)
            cursor = None
    if cursor is None:
        yield from _walk_with_stack(node, skip_types)
        return
    yield from _walk_with_cursor(cursor, skip_types)


def named_children(node: Any) -> list[Any]:
    """Return ``node``'s named children (punctuation and keywords excluded)."""
    if node is None:
        return []
    children = getattr(node, "named_children", None)
    if children is not None:
        return list(children)
    return [child for child in (getattr(node, "children", None) or ()) if child.is_named]


def children_of_type(node: Any, *types: str) -> list[Any]:
    """Return the direct children of ``node`` whose ``type`` is one of ``types``."""
    if node is None or not types:
        return []
    wanted = frozenset(types)
    return [child for child in (getattr(node, "children", None) or ()) if child.type in wanted]


def first_child_of_type(node: Any, *types: str) -> Any | None:
    """Return the first direct child of ``node`` matching ``types``, else ``None``."""
    if node is None or not types:
        return None
    wanted = frozenset(types)
    for child in getattr(node, "children", None) or ():
        if child.type in wanted:
            return child
    return None


def field(node: Any, name: str) -> Any | None:
    """Return the child stored under grammar field ``name`` (``node.name:`` in a query)."""
    if node is None:
        return None
    getter = getattr(node, "child_by_field_name", None)
    if not callable(getter):
        return None
    try:
        return getter(name)
    except Exception:
        return None


def ancestors(node: Any) -> Iterator[Any]:
    """Yield ``node``'s parents from the immediate one up to the tree root."""
    current = getattr(node, "parent", None) if node is not None else None
    seen = 0
    while current is not None and seen < 1000:
        yield current
        current = getattr(current, "parent", None)
        seen += 1


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


@lru_cache(maxsize=256)
def _compile_query(language_name: str, query_source: str) -> Any | None:
    """Compile and cache a tree-sitter query for one grammar."""
    module = _tree_sitter_module()
    language = get_ts_language(language_name)
    if module is None or language is None:
        return None

    query_cls = getattr(module, "Query", None)
    if query_cls is not None:
        try:
            return query_cls(language, query_source)
        except Exception as exc:
            logger.debug("Query(language, source) failed for %s: %s", language_name, exc)

    builder = getattr(language, "query", None)
    if callable(builder):
        try:
            return builder(query_source)
        except Exception as exc:
            logger.debug("Language.query() failed for %s: %s", language_name, exc)

    _warn_once(
        f"query:{language_name}:{hash(query_source)}",
        f"failed to compile tree-sitter query for '{language_name}'",
    )
    return None


def _raw_captures(query: Any, root: Any) -> Any:
    """Run ``query`` against ``root``, handling both the query and cursor call shapes."""
    captures = getattr(query, "captures", None)
    if callable(captures):
        try:
            return captures(root)
        except Exception as exc:
            logger.debug("query.captures() failed: %s", exc)

    cursor_cls = _query_cursor_class()
    if cursor_cls is not None:
        try:
            return cursor_cls(query).captures(root)
        except Exception as exc:
            logger.debug("QueryCursor(query).captures() failed: %s", exc)
    return None


def _normalize_captures(raw: Any) -> list[tuple[str, Any]]:
    """Normalise every known ``captures()`` return shape to ``(capture_name, node)``."""
    pairs: list[tuple[str, Any]] = []
    if raw is None:
        return pairs

    if isinstance(raw, dict):
        # tree-sitter 0.23: {capture_name: [node, ...]}
        for capture_name, nodes in raw.items():
            if nodes is None:
                continue
            for node in nodes if isinstance(nodes, list | tuple) else [nodes]:
                pairs.append((str(capture_name), node))
    else:
        # Older bindings: [(node, capture_name), ...]
        try:
            items = list(raw)
        except TypeError:
            return pairs
        for item in items:
            if not isinstance(item, tuple | list) or len(item) != 2:
                continue
            left, right = item
            if isinstance(left, str):
                pairs.append((left, right))
            elif isinstance(right, str):
                pairs.append((right, left))

    pairs.sort(key=lambda pair: (getattr(pair[1], "start_byte", 0), pair[0]))
    return pairs


def run_query(language_name: str, query_source: str, root: Any) -> list[tuple[str, Any]]:
    """Run a tree-sitter query and return its captures in source order.

    Compiled queries are cached per ``(language_name, query_source)``, so callers should
    keep query strings as module-level constants.

    Args:
        language_name: Grammar or analyzer language name (see :data:`TS_LANGUAGE_NAMES`).
        query_source: S-expression query text, e.g.
            ``"(function_definition name: (identifier) @fn)"``.
        root: The node to match against — usually ``tree.root_node``.

    Returns:
        ``[(capture_name, node), ...]`` sorted by ``node.start_byte``. Both the
        tree-sitter 0.23 ``dict`` shape and the older ``list[tuple[Node, str]]`` shape are
        normalised to this form. An unavailable grammar or an invalid query yields ``[]``
        — queries never raise.
    """
    if root is None:
        return []
    query = _compile_query(language_name, query_source)
    if query is None:
        return []
    return _normalize_captures(_raw_captures(query, root))


# ---------------------------------------------------------------------------
# Parser base class
# ---------------------------------------------------------------------------


@dataclass
class ParseOutput:
    """A parsed file together with the artefacts needed for further extraction.

    Extractors that need the AST (endpoint detection, complexity metrics, call graphs)
    take a :class:`ParseOutput`; everything that only needs the result takes ``file``.

    Attributes:
        file: The :class:`ParsedFile` produced by the parser (always present).
        tree: The tree-sitter ``Tree``, or ``None`` when tree-sitter or the grammar is
            unavailable, the file was too large, or parsing failed.
        source: The exact byte buffer ``tree`` was parsed from (empty for skipped files).
        language: The analyzer language value, e.g. ``"typescript"``.
    """

    file: ParsedFile
    tree: Any | None
    source: bytes
    language: str

    @property
    def root(self) -> Any | None:
        """The tree's root node, or ``None`` when there is no tree."""
        return getattr(self.tree, "root_node", None) if self.tree is not None else None

    @property
    def ok(self) -> bool:
        """True when a syntax tree was produced and no parse error was recorded."""
        return self.tree is not None and not self.file.parse_errors


class LanguageParser(ABC):
    """Base class for every language parser in the analyzer.

    Subclasses declare two class attributes and implement one method::

        class PythonParser(LanguageParser):
            language = "python"        # app.models.enums.Language value
            ts_language = "python"     # tree-sitter grammar name

            def _extract(self, tree, source, path): ...

    Everything else — the size guard, defensive decoding, ``content_hash``, ``loc``,
    ``is_test``, syntax-error reporting and containment of extraction bugs — is provided
    here so that no parser can abort a repository scan.
    """

    #: Analyzer language value recorded on the produced :class:`ParsedFile`.
    language: str = "unknown"

    #: tree-sitter grammar name passed to :func:`get_ts_parser`.
    ts_language: str = ""

    def parse(self, source: bytes, path: str) -> ParsedFile:
        """Parse ``source`` and return the extracted :class:`ParsedFile`.

        Args:
            source: Raw file bytes, exactly as read from disk or from git.
            path: Repository-relative path; normalised to POSIX form on the result.

        Returns:
            A :class:`ParsedFile`. On any failure the file is returned with populated
            ``parse_errors`` instead of an exception being raised.
        """
        return self.parse_detailed(source, path).file

    def parse_detailed(self, source: bytes, path: str) -> ParseOutput:
        """Parse ``source`` and return the file, its syntax tree and its bytes.

        Args:
            source: Raw file bytes.
            path: Repository-relative path.

        Returns:
            A :class:`ParseOutput`. ``tree`` is ``None`` when the file exceeded
            :data:`MAX_SOURCE_BYTES`, the grammar was unavailable or tree-sitter failed;
            in every such case ``output.file.parse_errors`` explains why.
        """
        data = _as_bytes(source)
        relative_path = normalize_path(path)
        parsed = self.new_parsed_file(data, relative_path, count_loc=False)

        if len(data) > MAX_SOURCE_BYTES:
            _add_error(
                parsed.parse_errors,
                f"file skipped: {len(data)} bytes exceeds the {MAX_SOURCE_BYTES} byte parse limit",
            )
            logger.debug("skipping oversized file %s (%d bytes)", relative_path, len(data))
            return ParseOutput(file=parsed, tree=None, source=b"", language=self.language)

        parsed.loc = _count_loc(data)

        grammar = _grammar_name(self.ts_language or self.language)
        parser = get_ts_parser(grammar)
        if parser is None:
            _add_error(
                parsed.parse_errors,
                f"tree-sitter grammar '{grammar}' unavailable; file indexed without symbols",
            )
            return ParseOutput(file=parsed, tree=None, source=data, language=self.language)

        nesting = _max_bracket_depth(data)
        if nesting > _MAX_NESTING_DEPTH:
            # Refused rather than attempted: see _MAX_NESTING_DEPTH. The file is still
            # indexed (loc, hash, language), just without symbols.
            _add_error(
                parsed.parse_errors,
                f"nesting depth {nesting} exceeds {_MAX_NESTING_DEPTH}; "
                "file indexed without symbols (generated or minified source)",
            )
            logger.warning("skipping tree-sitter for %s: nesting depth %d", relative_path, nesting)
            return ParseOutput(file=parsed, tree=None, source=data, language=self.language)

        try:
            tree = _parse_on_deep_stack(parser, data, grammar)
        except Exception as exc:
            logger.warning("tree-sitter failed on %s: %s", relative_path, exc)
            _add_error(parsed.parse_errors, _exception_summary(exc, "tree-sitter parse failed"))
            return ParseOutput(file=parsed, tree=None, source=data, language=self.language)

        root = getattr(tree, "root_node", None)
        if root is None:
            _add_error(parsed.parse_errors, "tree-sitter produced no root node")
            return ParseOutput(file=parsed, tree=None, source=data, language=self.language)

        syntax_error = _syntax_error_summary(root)
        if syntax_error is not None:
            _add_error(parsed.parse_errors, syntax_error)

        try:
            extracted = self._extract(tree, data, relative_path)
        except Exception as exc:
            logger.exception("extraction failed for %s", relative_path)
            _add_error(parsed.parse_errors, _exception_summary(exc, "extraction failed"))
            return ParseOutput(file=parsed, tree=tree, source=data, language=self.language)

        result = self._finalize(extracted, parsed)
        return ParseOutput(file=result, tree=tree, source=data, language=self.language)

    def new_parsed_file(self, source: bytes, path: str, *, count_loc: bool = True) -> ParsedFile:
        """Build a :class:`ParsedFile` pre-filled with this file's metadata.

        Subclasses may use this inside :meth:`_extract` instead of recomputing
        ``content_hash`` / ``loc`` / ``is_test`` by hand.

        Args:
            source: Raw file bytes.
            path: Repository-relative path (normalised here).
            count_loc: When False, ``loc`` is left at 0 for the caller to fill in.
        """
        data = _as_bytes(source)
        relative_path = normalize_path(path)
        return ParsedFile(
            path=relative_path,
            language=self.language,
            content_hash=content_hash(data),
            size_bytes=len(data),
            loc=_count_loc(data) if count_loc else 0,
            is_test=is_test_path(relative_path),
        )

    def _finalize(self, extracted: Any, base: ParsedFile) -> ParsedFile:
        """Reconcile a subclass result with the authoritative file-level metadata."""
        if not isinstance(extracted, ParsedFile):
            if extracted is not None:
                _add_error(
                    base.parse_errors,
                    f"{type(self).__name__}._extract returned "
                    f"{type(extracted).__name__}, expected ParsedFile",
                )
            return base

        # Metadata derived purely from the bytes is owned by this base class.
        extracted.path = base.path
        extracted.language = base.language
        extracted.content_hash = base.content_hash
        extracted.size_bytes = base.size_bytes
        if not extracted.loc:
            extracted.loc = base.loc
        extracted.is_test = bool(extracted.is_test or base.is_test)
        for note in base.parse_errors:
            _add_error(extracted.parse_errors, note)
        return extracted

    @abstractmethod
    def _extract(self, tree: Any, source: bytes, path: str) -> ParsedFile:
        """Extract symbols, imports, calls and inheritance from a syntax tree.

        Implementations receive a valid tree (the caller has already handled missing
        grammars and oversized files) and should return a fully populated
        :class:`ParsedFile`. ``path``/``language``/``content_hash``/``size_bytes`` are
        overwritten by :meth:`parse_detailed`, so placeholder values are acceptable — use
        :meth:`new_parsed_file` to get them for free.

        Raising is allowed but discouraged: the exception is caught, summarised into
        ``parse_errors`` and the file is indexed without symbols.
        """
        raise NotImplementedError

    def __repr__(self) -> str:
        """Return a debug representation naming the language and grammar."""
        return f"<{type(self).__name__} language={self.language!r} grammar={self.ts_language!r}>"


# ---------------------------------------------------------------------------
# Source-level helpers used by the base class
# ---------------------------------------------------------------------------


def _count_loc(source: bytes) -> int:
    """Return the number of non-empty lines in ``source``.

    Decoding is defensive (UTF-8 with ``errors="replace"``) so that latin-1 sources and
    files with a stray byte still produce a usable line count instead of raising.
    """
    if not source:
        return 0
    try:
        text = source.decode("utf-8", "replace")
    except Exception:
        return 0
    return sum(1 for line in text.splitlines() if line.strip())


def _syntax_error_summary(root: Any) -> str | None:
    """Return a one-line description of a tree's syntax errors, or ``None`` if clean.

    Only the first :data:`_MAX_REPORTED_ERROR_NODES` positions are reported; the search
    descends exclusively into subtrees flagged by ``has_error``, so a clean file costs one
    attribute read.
    """
    if not _node_flag(root, "has_error"):
        return None

    positions: list[str] = []
    stack: list[Any] = [root]
    while stack and len(positions) < _MAX_REPORTED_ERROR_NODES:
        node = stack.pop()
        is_missing = _node_flag(node, "is_missing")
        if node.type == "ERROR" or _node_flag(node, "is_error") or is_missing:
            row, column = _point(node, "start_point")
            label = "missing" if is_missing else "error"
            positions.append(f"{label}@{row + 1}:{column + 1}")
            # Report the outermost failures only — nested noise is not actionable.
            continue
        children = getattr(node, "children", None) or ()
        for child in reversed(list(children)):
            if (
                child.type == "ERROR"
                or _node_flag(child, "has_error")
                or _node_flag(child, "is_missing")
            ):
                stack.append(child)

    if not positions:
        return "syntax errors detected (no ERROR node located)"
    return "syntax errors at " + ", ".join(positions)
