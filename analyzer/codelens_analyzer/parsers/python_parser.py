from __future__ import annotations

# Python language parser for the CodeLens analyzer.
#
# Turns a tree-sitter Python syntax tree into a fully populated `ParsedFile`: symbols
# (functions, methods, classes, enums, properties, constants, type aliases), imports,
# call sites and inheritance edges. It never imports, executes or evaluates the analysed
# source — everything is derived from the syntax tree and the raw bytes.
#
# Design notes
# ------------
# * **One traversal.** `_PythonExtractor.run` walks the tree once with an explicit stack
#   and a scope stack, so qualified names and the enclosing symbol of a call site are
#   known without re-walking ancestors per node. Comment spans are collected during that
#   same pass and consumed afterwards by the body-fingerprint pass.
# * **No parser state.** `get_parser()` caches one `PythonParser` instance process-wide and
#   `_extract` runs outside the tree-sitter lock, so every mutable value lives on a
#   per-call `_PythonExtractor`, never on the parser.
# * **Fingerprints.** `ParsedSymbol.body_fingerprint` is the SHA-256 of the symbol's body
#   with comments and the docstring removed and whitespace runs collapsed. Comparing it
#   between two commits separates "signature changed" from "body changed" from
#   "reformatted only", which is what the diff engine and the risk engine consume.
# * **Defensive.** Malformed input yields a `ParsedFile` with `parse_errors`; the base
#   class contains any exception escaping this module so one bad file cannot abort a scan.
import logging
import re
from bisect import bisect_left
from inspect import cleandoc
from typing import Any, NamedTuple

from ..models import (
    ParsedCall,
    ParsedFile,
    ParsedImport,
    ParsedInheritance,
    ParsedSymbol,
    content_hash,
)
from .base import (
    MAX_PARSE_ERRORS,
    LanguageParser,
    children_of_type,
    field,
    first_child_of_type,
    named_children,
    node_span,
    node_text,
)

logger = logging.getLogger(__name__)

__all__ = ["PYTHON_BUILTINS", "PythonParser"]


# ---------------------------------------------------------------------------
# Tuning constants
# ---------------------------------------------------------------------------

#: Maximum characters kept from a docstring (the rest is noise for an LLM prompt).
_MAX_DOCSTRING_CHARS = 1000

#: Maximum characters kept from a rendered signature.
_MAX_SIGNATURE_CHARS = 1000

#: Maximum characters kept from a single parameter, a return type or a receiver
#: expression. Generated code occasionally produces multi-kilobyte annotations.
_MAX_PARAMETER_CHARS = 300
_MAX_TYPE_CHARS = 300
_MAX_RECEIVER_CHARS = 200

#: Maximum characters kept from `ParsedImport.raw` and from an assignment signature.
_MAX_RAW_CHARS = 300

#: Maximum characters of a dotted qualified name (pathological nesting guard).
_MAX_QUALIFIED_NAME_CHARS = 500

#: Upper bounds that keep a single hostile or generated file from exhausting memory.
_MAX_SYMBOLS = 20_000
_MAX_CALLS = 50_000

#: Depth caps for the small recursive helpers (destructuring targets, callee unwrapping).
_MAX_TARGET_DEPTH = 8
_MAX_CALLEE_DEPTH = 16

#: Guard against a chain of `a = b = c = ...` assignments longer than this.
_MAX_ASSIGNMENT_CHAIN = 16


# ---------------------------------------------------------------------------
# Classification tables
# ---------------------------------------------------------------------------

#: Builtins that are skipped when recording call sites.
#:
#: These names appear in nearly every function and resolve to CPython itself, never to a
#: symbol in the analysed repository, so recording them would swamp the call graph without
#: adding a single useful edge. The set is deliberately small and limited to *pure noise*:
#: name-shadowing (a local `def len(...)`) is rare, and builtins a security or I/O rule may
#: want to see — `eval`, `exec`, `compile`, `__import__`, `globals`, `locals`, `open` — are
#: intentionally **not** listed. Only unqualified calls are filtered; `obj.len()` and
#: `np.sum()` keep their edges because they carry a receiver.
PYTHON_BUILTINS: frozenset[str] = frozenset(
    {
        "abs",
        "all",
        "any",
        "ascii",
        "bin",
        "bool",
        "bytearray",
        "bytes",
        "callable",
        "chr",
        "classmethod",
        "complex",
        "dict",
        "dir",
        "divmod",
        "enumerate",
        "filter",
        "float",
        "format",
        "frozenset",
        "getattr",
        "hasattr",
        "hash",
        "hex",
        "id",
        "input",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "map",
        "max",
        "min",
        "next",
        "object",
        "oct",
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

#: Base classes that turn a ``class_definition`` into a ``SymbolType.ENUM`` symbol.
_ENUM_BASES: frozenset[str] = frozenset(
    {"Enum", "IntEnum", "StrEnum", "Flag", "IntFlag", "ReprEnum"}
)

#: Base classes recorded as ``kind="implements"`` rather than ``"extends"``.
_INTERFACE_BASES: frozenset[str] = frozenset({"Protocol", "ABC"})

#: Suffixes that mark a base class as an interface by convention.
_INTERFACE_SUFFIXES: tuple[str, ...] = ("Interface", "Protocol")

#: Bare decorator names that turn a method into a ``SymbolType.PROPERTY`` symbol.
_PROPERTY_DECORATORS: frozenset[str] = frozenset({"property", "cached_property"})

#: Decorator suffixes produced by the ``@x.setter`` / ``@x.getter`` / ``@x.deleter`` family.
_PROPERTY_SUFFIXES: tuple[str, ...] = (".setter", ".getter", ".deleter")

#: Decorators that mark a symbol as test code regardless of the file's path.
_PYTEST_DECORATOR_PREFIXES: tuple[str, ...] = ("pytest.", "mark.", "parametrize", "fixture")

#: Decorators that remove the implicit ``self``/``cls`` first parameter.
_STATIC_DECORATORS: frozenset[str] = frozenset({"staticmethod", "builtins.staticmethod"})

#: Right-hand-side factories that make an assignment a type alias.
_TYPE_ALIAS_FACTORIES: frozenset[str] = frozenset(
    {"TypeVar", "NewType", "ParamSpec", "TypeVarTuple", "TypeAlias"}
)

#: Annotations that make an assignment a type alias (``X: TypeAlias = ...``).
_TYPE_ALIAS_ANNOTATIONS: frozenset[str] = frozenset({"TypeAlias"})

#: Imports that identify a Python test module when combined with test-named symbols.
_TEST_FRAMEWORK_MODULES: frozenset[str] = frozenset(
    {"pytest", "unittest", "nose", "nose2", "hypothesis", "testtools", "_pytest"}
)

#: Module-level assignments that describe the module rather than declare a symbol.
_SKIP_ASSIGNMENT_NAMES: frozenset[str] = frozenset({"__all__"})

#: ``parameters`` children that are punctuation rather than parameters.
_PARAMETER_SKIP_TYPES: frozenset[str] = frozenset(
    {"comment", "positional_separator", "keyword_separator"}
)

#: ``parameters`` children whose leading identifier is the parameter's name.
_PARAMETER_WRAPPERS: frozenset[str] = frozenset(
    {
        "typed_parameter",
        "default_parameter",
        "typed_default_parameter",
        "list_splat_pattern",
        "dictionary_splat_pattern",
    }
)

#: Destructuring targets on the left of an assignment.
_PATTERN_CONTAINERS: frozenset[str] = frozenset({"pattern_list", "tuple_pattern", "list_pattern"})

#: Import statement node types handled by :meth:`_PythonExtractor._handle_import`.
_IMPORT_TYPES: frozenset[str] = frozenset(
    {"import_statement", "import_from_statement", "future_import_statement"}
)

#: Node types the traversal reacts to. Checking membership once lets the overwhelming
#: majority of nodes (identifiers, operators, literals) skip the dispatch chain entirely.
_HANDLED_TYPES: frozenset[str] = _IMPORT_TYPES | frozenset(
    {
        "call",
        "class_definition",
        "comment",
        "decorated_definition",
        "expression_statement",
        "function_definition",
        "if_statement",
        "type_alias_statement",
    }
)

#: ``UPPER_SNAKE_CASE`` (optionally underscore-prefixed) marks a module/class constant.
_UPPER_SNAKE_RE = re.compile(r"^_{0,2}[A-Z][A-Z0-9_]*$")

#: Sentinel pushed on the traversal stack to pop the scope stack on the way back up.
_POP_SCOPE = object()


class _Scope(NamedTuple):
    """One frame of the lexical scope stack maintained during traversal.

    Attributes:
        qualified_name: Dotted path of the enclosing symbol, ``None`` at module level.
        kind: ``"module"``, ``"class"`` or ``"function"``.
        name: Bare name of the enclosing symbol (``""`` at module level).
        class_name: Name of the innermost enclosing class, used for test detection.
    """

    qualified_name: str | None
    kind: str
    name: str
    class_name: str | None


_MODULE_SCOPE = _Scope(qualified_name=None, kind="module", name="", class_name=None)


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def _normalize_ws(text: str) -> str:
    """Collapse every whitespace run in ``text`` to a single space and strip the ends."""
    return " ".join(text.split())


def _join_qualified(prefix: str | None, name: str) -> str:
    """Join a scope prefix and a symbol name into a dotted qualified name."""
    if not prefix:
        return name[:_MAX_QUALIFIED_NAME_CHARS]
    return f"{prefix}.{name}"[:_MAX_QUALIFIED_NAME_CHARS]


def _simple_name(text: str) -> str:
    """Reduce a dotted, subscripted expression to its bare identifier.

    ``"typing.Protocol"`` -> ``"Protocol"``, ``"enum.IntEnum"`` -> ``"IntEnum"``,
    ``"Generic[T]"`` -> ``"Generic"``.
    """
    core = text.split("[", 1)[0].split("(", 1)[0].strip()
    return core.rsplit(".", 1)[-1].strip()


def _node_key(node: Any) -> int:
    """Return a stable identity for a tree-sitter node.

    ``Node.id`` is stable across the different Python objects the bindings hand back for
    one underlying node; ``start_byte`` is a safe fallback for bindings without it.
    """
    key = getattr(node, "id", None)
    if isinstance(key, int):
        return key
    return int(getattr(node, "start_byte", 0) or 0)


def _string_value(node: Any, source: bytes) -> str:
    """Return the textual content of a ``string`` node, without quotes or prefix."""
    parts = [node_text(child, source) for child in children_of_type(node, "string_content")]
    return "".join(parts)


def _literal_string(node: Any, source: bytes) -> str | None:
    """Return the value of a ``string`` / ``concatenated_string`` node, else ``None``."""
    if node is None:
        return None
    if node.type == "string":
        return _string_value(node, source)
    if node.type == "concatenated_string":
        return "".join(_string_value(child, source) for child in children_of_type(node, "string"))
    return None


def _is_property_decorator(decorator: str) -> bool:
    """True when ``decorator`` turns a method into a property-style accessor."""
    head = decorator.split("(", 1)[0].strip()
    if _simple_name(head) in _PROPERTY_DECORATORS:
        return True
    return any(head.endswith(suffix) for suffix in _PROPERTY_SUFFIXES)


def _is_pytest_decorator(decorator: str) -> bool:
    """True when ``decorator`` is a pytest marker, fixture or parametrisation."""
    head = decorator.split("(", 1)[0].strip()
    return any(head.startswith(prefix) for prefix in _PYTEST_DECORATOR_PREFIXES)


def _is_static_decorator(decorators: tuple[str, ...]) -> bool:
    """True when the decorators drop the implicit ``self`` / ``cls`` parameter."""
    return any(decorator.split("(", 1)[0].strip() in _STATIC_DECORATORS for decorator in decorators)


def _inheritance_kind(base_name: str) -> str:
    """Classify a base class as ``"implements"`` (interface-like) or ``"extends"``."""
    simple = _simple_name(base_name)
    if simple in _INTERFACE_BASES:
        return "implements"
    if any(simple.endswith(suffix) for suffix in _INTERFACE_SUFFIXES):
        return "implements"
    return "extends"


def _parameter_name(node: Any, source: bytes) -> str:
    """Return the bare name of a ``parameters`` child (``"args"`` for ``*args``)."""
    current = node
    for _ in range(_MAX_TARGET_DEPTH):
        if current is None:
            return ""
        if current.type == "identifier":
            return node_text(current, source)
        identifier = first_child_of_type(current, "identifier")
        if identifier is not None:
            return node_text(identifier, source)
        if current.type not in _PARAMETER_WRAPPERS:
            return ""
        children = named_children(current)
        current = children[0] if children else None
    return ""


def _callee_and_receiver(node: Any, source: bytes, depth: int = 0) -> tuple[str, str | None]:
    """Split a call's function expression into ``(callee, receiver)``.

    ``self.svc.calculate`` -> ``("calculate", "self.svc")``, ``mod.fn`` ->
    ``("fn", "mod")``, ``fn`` -> ``("fn", None)``. Indexed and chained callables fall back
    to the nearest identifier: ``handlers[key]()`` -> ``("handlers", None)``,
    ``obj.build().run()`` -> ``("run", "obj.build()")``. An expression with no identifier
    at all (a called literal or comprehension) returns ``("", None)`` and the call is
    dropped rather than recorded as noise.
    """
    if node is None or depth > _MAX_CALLEE_DEPTH:
        return ("", None)
    node_type = node.type
    if node_type == "identifier":
        return (node_text(node, source), None)
    if node_type == "attribute":
        attribute = field(node, "attribute")
        obj = field(node, "object")
        callee = node_text(attribute, source) if attribute is not None else ""
        receiver = _normalize_ws(node_text(obj, source)) if obj is not None else ""
        return (callee, receiver[:_MAX_RECEIVER_CHARS] or None)
    if node_type in ("parenthesized_expression", "await"):
        children = named_children(node)
        if children:
            return _callee_and_receiver(children[0], source, depth + 1)
        return ("", None)
    if node_type == "subscript":
        return _callee_and_receiver(field(node, "value"), source, depth + 1)
    if node_type == "call":
        return _callee_and_receiver(field(node, "function"), source, depth + 1)
    return ("", None)


def _argument_count(node: Any) -> int:
    """Count the arguments of a call, ignoring interleaved comments."""
    if node is None:
        return 0
    if node.type != "argument_list":
        # `sum(x for x in xs)` passes a bare generator expression.
        return 1
    return sum(1 for child in named_children(node) if child.type != "comment")


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


class _PythonExtractor:
    """Single-use extractor holding all mutable state for one file.

    A new instance is created per :meth:`PythonParser._extract` call because the parser
    itself is a process-wide cached singleton that may run on several worker threads.
    """

    __slots__ = (
        "_all_names",
        "_comment_spans",
        "_decorators",
        "_fingerprints",
        "_module_symbols",
        "_test_candidates",
        "_type_checking_ranges",
        "parsed",
        "scopes",
        "source",
        "tree",
    )

    def __init__(self, tree: Any, source: bytes, parsed: ParsedFile) -> None:
        self.tree = tree
        self.source = source
        self.parsed = parsed
        self.scopes: list[_Scope] = [_MODULE_SCOPE]
        self._decorators: dict[int, tuple[str, ...]] = {}
        self._comment_spans: list[tuple[int, int]] = []
        self._type_checking_ranges: list[tuple[int, int]] = []
        self._fingerprints: list[tuple[ParsedSymbol, Any, tuple[int, int] | None]] = []
        self._test_candidates: list[tuple[ParsedSymbol, str | None]] = []
        self._module_symbols: list[ParsedSymbol] = []
        self._all_names: set[str] | None = None

    # -- public entry point -------------------------------------------------

    def run(self) -> ParsedFile:
        """Traverse the tree once and return the populated :class:`ParsedFile`."""
        root = getattr(self.tree, "root_node", None)
        if root is None:
            return self.parsed

        stack: list[Any] = [root]
        scopes = self.scopes
        while stack:
            item = stack.pop()
            if item is _POP_SCOPE:
                if len(scopes) > 1:
                    scopes.pop()
                continue

            pushed_scope = False
            node_type = item.type
            if node_type in _HANDLED_TYPES:
                if node_type == "comment":
                    self._comment_spans.append((item.start_byte, item.end_byte))
                    continue
                if node_type == "call":
                    self._handle_call(item)
                elif node_type == "function_definition":
                    pushed_scope = self._handle_function(item)
                elif node_type == "class_definition":
                    pushed_scope = self._handle_class(item)
                elif node_type == "decorated_definition":
                    self._handle_decorated(item)
                elif node_type == "expression_statement":
                    self._handle_expression_statement(item)
                elif node_type == "type_alias_statement":
                    self._handle_type_alias_statement(item)
                elif node_type == "if_statement":
                    self._handle_if_statement(item)
                else:
                    self._handle_import(item)

            if pushed_scope:
                stack.append(_POP_SCOPE)
            children = named_children(item)
            if children:
                children.reverse()
                stack.extend(children)

        self._finalize_fingerprints()
        self._finalize_exports()
        self._finalize_tests()
        return self.parsed

    # -- notes --------------------------------------------------------------

    def _note(self, message: str) -> None:
        """Record a non-fatal extraction note on the file, de-duplicated."""
        errors = self.parsed.parse_errors
        if message not in errors and len(errors) < MAX_PARSE_ERRORS:
            logger.debug("%s: %s", self.parsed.path, message)
            errors.append(message)

    def _add_symbol(self, symbol: ParsedSymbol) -> bool:
        """Append ``symbol`` unless the per-file symbol budget is exhausted."""
        symbols = self.parsed.symbols
        if len(symbols) >= _MAX_SYMBOLS:
            self._note(f"symbol limit reached ({_MAX_SYMBOLS}); remaining declarations skipped")
            return False
        symbols.append(symbol)
        return True

    # -- definitions --------------------------------------------------------

    def _handle_decorated(self, node: Any) -> None:
        """Record the decorators of a ``decorated_definition`` for its inner definition."""
        inner = field(node, "definition")
        if inner is None:
            return
        decorators: list[str] = []
        for child in children_of_type(node, "decorator"):
            text = _normalize_ws(node_text(child, self.source))
            if text.startswith("@"):
                text = text[1:].strip()
            if text:
                decorators.append(text[:_MAX_RAW_CHARS])
        if decorators:
            self._decorators[_node_key(inner)] = tuple(decorators)

    def _handle_function(self, node: Any) -> bool:
        """Extract a function / method / property symbol and enter its scope."""
        scope = self.scopes[-1]
        decorators = self._decorators.pop(_node_key(node), ())
        name_node = field(node, "name")
        name = node_text(name_node, self.source) if name_node is not None else "<lambda>"
        qualified_name = _join_qualified(scope.qualified_name, name)

        in_class = scope.kind == "class"
        symbol_type = "method" if in_class else "function"
        if in_class and any(_is_property_decorator(item) for item in decorators):
            symbol_type = "property"

        parameters_node = field(node, "parameters")
        return_node = field(node, "return_type")
        body = field(node, "body")
        docstring, docstring_span = self._docstring(body)

        symbol = ParsedSymbol(
            name=name,
            qualified_name=qualified_name,
            symbol_type=symbol_type,
            span=node_span(node),
            language="python",
            signature=self._callable_signature(node, parameters_node, return_node),
            parent_qualified_name=scope.qualified_name,
            docstring=docstring,
            decorators=list(decorators),
            parameters=self._parameters(
                parameters_node,
                drop_receiver=in_class and not _is_static_decorator(decorators),
            ),
            return_type=self._type_text(return_node),
            is_exported=not name.startswith("_"),
            is_async=bool(children_of_type(node, "async")),
            is_test=False,
            body_fingerprint=None,
        )
        if self._add_symbol(symbol):
            self._fingerprints.append((symbol, body, docstring_span))
            self._test_candidates.append((symbol, scope.class_name))
            if scope.qualified_name is None:
                self._module_symbols.append(symbol)

        self.scopes.append(
            _Scope(
                qualified_name=qualified_name,
                kind="function",
                name=name,
                class_name=scope.class_name,
            )
        )
        return True

    def _handle_class(self, node: Any) -> bool:
        """Extract a class / enum symbol plus its inheritance edges and enter its scope."""
        scope = self.scopes[-1]
        decorators = self._decorators.pop(_node_key(node), ())
        name_node = field(node, "name")
        name = node_text(name_node, self.source) if name_node is not None else "<class>"
        qualified_name = _join_qualified(scope.qualified_name, name)

        superclasses = field(node, "superclasses")
        bases = self._base_classes(superclasses)
        symbol_type = "enum" if any(_simple_name(b) in _ENUM_BASES for b, _ in bases) else "class"

        body = field(node, "body")
        docstring, docstring_span = self._docstring(body)

        symbol = ParsedSymbol(
            name=name,
            qualified_name=qualified_name,
            symbol_type=symbol_type,
            span=node_span(node),
            language="python",
            signature=self._class_signature(node, superclasses),
            parent_qualified_name=scope.qualified_name,
            docstring=docstring,
            decorators=list(decorators),
            parameters=[],
            return_type=None,
            is_exported=not name.startswith("_"),
            is_async=False,
            is_test=False,
            body_fingerprint=None,
        )
        if self._add_symbol(symbol):
            self._fingerprints.append((symbol, body, docstring_span))
            self._test_candidates.append((symbol, scope.class_name))
            if scope.qualified_name is None:
                self._module_symbols.append(symbol)

        for base_name, line in bases:
            self.parsed.inheritance.append(
                ParsedInheritance(
                    child_qualified_name=qualified_name,
                    base_name=base_name,
                    kind=_inheritance_kind(base_name),
                    line=line,
                )
            )

        self.scopes.append(
            _Scope(qualified_name=qualified_name, kind="class", name=name, class_name=name)
        )
        return True

    def _base_classes(self, superclasses: Any) -> list[tuple[str, int]]:
        """Return ``(base_name, line)`` for every positional base in an argument list."""
        if superclasses is None:
            return []
        bases: list[tuple[str, int]] = []
        for child in named_children(superclasses):
            if child.type in ("keyword_argument", "comment", "list_splat", "dictionary_splat"):
                continue
            text = _normalize_ws(node_text(child, self.source))[:_MAX_TYPE_CHARS]
            if text:
                bases.append((text, node_span(child).start_line))
        return bases

    # -- assignments --------------------------------------------------------

    def _handle_expression_statement(self, node: Any) -> None:
        """Turn a module-level or class-level assignment into a symbol."""
        scope = self.scopes[-1]
        if scope.kind not in ("module", "class"):
            return
        assignment = first_child_of_type(node, "assignment")
        if assignment is None:
            return

        annotation = field(assignment, "type")
        annotation_text = self._type_text(annotation)

        targets: list[tuple[str, Any]] = []
        value: Any = None
        current: Any = assignment
        for _ in range(_MAX_ASSIGNMENT_CHAIN):
            if current is None or current.type != "assignment":
                break
            targets.extend(self._assignment_targets(field(current, "left")))
            right = field(current, "right")
            if right is not None and right.type == "assignment":
                current = right
                continue
            value = right
            break

        if not targets:
            return

        is_module_scope = scope.kind == "module"
        span = node_span(assignment)
        signature = _normalize_ws(node_text(assignment, self.source))[:_MAX_RAW_CHARS]
        value_simple = ""
        if value is not None and value.type == "call":
            callee, _receiver = _callee_and_receiver(field(value, "function"), self.source)
            value_simple = _simple_name(callee)

        for name, _target_node in targets:
            if is_module_scope and name in _SKIP_ASSIGNMENT_NAMES:
                if name == "__all__":
                    self._collect_all_names(value)
                continue
            symbol_type = self._assignment_symbol_type(name, annotation_text, value_simple)
            symbol = ParsedSymbol(
                name=name,
                qualified_name=_join_qualified(scope.qualified_name, name),
                symbol_type=symbol_type,
                span=span,
                language="python",
                signature=signature or None,
                parent_qualified_name=scope.qualified_name,
                docstring=None,
                decorators=[],
                parameters=[],
                return_type=annotation_text,
                is_exported=not name.startswith("_"),
                is_async=False,
                is_test=False,
                body_fingerprint=None,
            )
            if self._add_symbol(symbol):
                self._fingerprints.append((symbol, value, None))
                self._test_candidates.append((symbol, scope.class_name))
                if is_module_scope:
                    self._module_symbols.append(symbol)

    def _assignment_symbol_type(self, name: str, annotation: str | None, factory: str) -> str:
        """Classify an assignment as ``type_alias``, ``constant`` or ``variable``."""
        if annotation and _simple_name(annotation) in _TYPE_ALIAS_ANNOTATIONS:
            return "type_alias"
        if factory in _TYPE_ALIAS_FACTORIES:
            return "type_alias"
        if _UPPER_SNAKE_RE.match(name):
            return "constant"
        return "variable"

    def _assignment_targets(self, node: Any, depth: int = 0) -> list[tuple[str, Any]]:
        """Return the plain-identifier targets on the left of an assignment.

        Attribute and subscript targets (``self.x = 1``, ``registry["k"] = v``) are not
        declarations and are skipped.
        """
        if node is None or depth > _MAX_TARGET_DEPTH:
            return []
        if node.type == "identifier":
            return [(node_text(node, self.source), node)]
        if node.type in _PATTERN_CONTAINERS:
            targets: list[tuple[str, Any]] = []
            for child in named_children(node):
                targets.extend(self._assignment_targets(child, depth + 1))
            return targets
        return []

    def _leading_identifier(self, node: Any) -> str:
        """Return the first identifier found by descending ``node``'s leftmost children."""
        current = node
        for _ in range(_MAX_TARGET_DEPTH):
            if current is None:
                return ""
            if current.type == "identifier":
                return node_text(current, self.source)
            identifier = first_child_of_type(current, "identifier")
            if identifier is not None:
                return node_text(identifier, self.source)
            children = named_children(current)
            current = children[0] if children else None
        return ""

    def _collect_all_names(self, value: Any) -> None:
        """Record the string members of a module-level ``__all__`` assignment."""
        if value is None or value.type not in ("list", "tuple", "set"):
            return
        names = self._all_names if self._all_names is not None else set()
        for child in named_children(value):
            text = _literal_string(child, self.source)
            if text:
                names.add(text.strip())
        self._all_names = names

    def _handle_type_alias_statement(self, node: Any) -> None:
        """Extract a PEP 695 ``type X = ...`` alias.

        The analyzer itself targets Python 3.11 and cannot use this syntax, but repositories
        it scans can, and the grammar parses it.
        """
        scope = self.scopes[-1]
        name = self._leading_identifier(field(node, "left"))
        if not name:
            return
        symbol = ParsedSymbol(
            name=name,
            qualified_name=_join_qualified(scope.qualified_name, name),
            symbol_type="type_alias",
            span=node_span(node),
            language="python",
            signature=_normalize_ws(node_text(node, self.source))[:_MAX_RAW_CHARS] or None,
            parent_qualified_name=scope.qualified_name,
            docstring=None,
            decorators=[],
            parameters=[],
            return_type=self._type_text(field(node, "right")),
            is_exported=not name.startswith("_"),
            is_async=False,
            is_test=False,
            body_fingerprint=None,
        )
        if self._add_symbol(symbol):
            self._fingerprints.append((symbol, field(node, "right"), None))
            self._test_candidates.append((symbol, scope.class_name))
            if scope.qualified_name is None:
                self._module_symbols.append(symbol)

    # -- imports ------------------------------------------------------------

    def _handle_if_statement(self, node: Any) -> None:
        """Remember the body of an ``if TYPE_CHECKING:`` block as type-only territory."""
        condition = field(node, "condition")
        if condition is None:
            return
        text = _normalize_ws(node_text(condition, self.source))
        if " " in text or _simple_name(text) != "TYPE_CHECKING":
            return
        consequence = field(node, "consequence")
        if consequence is not None:
            self._type_checking_ranges.append((consequence.start_byte, consequence.end_byte))

    def _in_type_checking(self, start_byte: int) -> bool:
        """True when ``start_byte`` falls inside a recorded ``if TYPE_CHECKING:`` body."""
        return any(start <= start_byte < end for start, end in self._type_checking_ranges)

    def _handle_import(self, node: Any) -> None:
        """Extract every :class:`ParsedImport` carried by one import statement."""
        raw = _normalize_ws(node_text(node, self.source))[:_MAX_RAW_CHARS]
        line = node_span(node).start_line
        type_only = self._in_type_checking(node.start_byte)

        if node.type == "import_statement":
            for child in named_children(node):
                if child.type == "dotted_name":
                    module = _normalize_ws(node_text(child, self.source)).replace(" ", "")
                    alias = None
                elif child.type == "aliased_import":
                    name_node = field(child, "name")
                    alias_node = field(child, "alias")
                    module = _normalize_ws(node_text(name_node, self.source)).replace(" ", "")
                    alias = node_text(alias_node, self.source) if alias_node is not None else None
                else:
                    continue
                if not module:
                    continue
                self.parsed.imports.append(
                    ParsedImport(
                        module=module,
                        names=[],
                        alias=alias,
                        is_relative=False,
                        level=0,
                        line=line,
                        raw=raw,
                        is_type_only=type_only,
                    )
                )
            return

        module, level, module_start = self._from_module(node)
        names: list[tuple[str, str | None]] = []
        for child in named_children(node):
            if child.start_byte == module_start:
                continue
            child_type = child.type
            if child_type == "dotted_name":
                imported = _normalize_ws(node_text(child, self.source)).replace(" ", "")
                if imported:
                    names.append((imported, None))
            elif child_type == "aliased_import":
                name_node = field(child, "name")
                alias_node = field(child, "alias")
                imported = _normalize_ws(node_text(name_node, self.source)).replace(" ", "")
                alias = node_text(alias_node, self.source) if alias_node is not None else None
                if imported:
                    names.append((imported, alias or None))
            elif child_type == "wildcard_import":
                names.append(("*", None))

        if not module and not names:
            return
        self.parsed.imports.append(
            ParsedImport(
                module=module,
                names=names,
                alias=None,
                is_relative=level > 0,
                level=level,
                line=line,
                raw=raw,
                is_type_only=type_only,
            )
        )

    def _from_module(self, node: Any) -> tuple[str, int, int]:
        """Return ``(module, level, module_node_start_byte)`` for a from-import.

        ``module`` never carries the leading dots of a relative import — the dot count is
        reported separately in ``level``, mirroring :class:`ast.ImportFrom`. ``from . import
        x`` therefore yields ``("", 1)`` and ``from ..pkg import a`` yields ``("pkg", 2)``.
        """
        if node.type == "future_import_statement":
            return ("__future__", 0, -1)
        module_node = field(node, "module_name")
        if module_node is None:
            return ("", 0, -1)
        start = module_node.start_byte
        if module_node.type != "relative_import":
            return (_normalize_ws(node_text(module_node, self.source)).replace(" ", ""), 0, start)
        prefix = first_child_of_type(module_node, "import_prefix")
        level = node_text(prefix, self.source).count(".") if prefix is not None else 0
        dotted = first_child_of_type(module_node, "dotted_name")
        module = _normalize_ws(node_text(dotted, self.source)).replace(" ", "") if dotted else ""
        return (module, level, start)

    # -- calls --------------------------------------------------------------

    def _handle_call(self, node: Any) -> None:
        """Record a call site, skipping unqualified calls to noisy builtins."""
        calls = self.parsed.calls
        if len(calls) >= _MAX_CALLS:
            self._note(f"call limit reached ({_MAX_CALLS}); remaining call sites skipped")
            return
        callee, receiver = _callee_and_receiver(field(node, "function"), self.source)
        if not callee:
            return
        if receiver is None and callee in PYTHON_BUILTINS:
            return
        calls.append(
            ParsedCall(
                callee=callee,
                receiver=receiver,
                enclosing_qualified_name=self.scopes[-1].qualified_name,
                line=node_span(node).start_line,
                argument_count=_argument_count(field(node, "arguments")),
                is_method=receiver is not None,
            )
        )

    # -- rendering helpers --------------------------------------------------

    def _slice(self, start: int, end: int) -> str:
        """Decode ``source[start:end]`` defensively."""
        if end <= start:
            return ""
        return self.source[start:end].decode("utf-8", "replace")

    def _callable_signature(self, node: Any, parameters: Any, return_node: Any) -> str | None:
        """Render ``def name(params) -> return`` as a single whitespace-normalised line."""
        start = node.start_byte
        if return_node is not None:
            end = return_node.end_byte
        elif parameters is not None:
            end = parameters.end_byte
        else:
            name_node = field(node, "name")
            end = name_node.end_byte if name_node is not None else start
        return _normalize_ws(self._slice(start, end))[:_MAX_SIGNATURE_CHARS] or None

    def _class_signature(self, node: Any, superclasses: Any) -> str | None:
        """Render ``class Name(Base, ...)`` as a single whitespace-normalised line."""
        start = node.start_byte
        if superclasses is not None:
            end = superclasses.end_byte
        else:
            type_parameters = field(node, "type_parameters")
            name_node = field(node, "name")
            anchor = type_parameters if type_parameters is not None else name_node
            end = anchor.end_byte if anchor is not None else start
        return _normalize_ws(self._slice(start, end))[:_MAX_SIGNATURE_CHARS] or None

    def _type_text(self, node: Any) -> str | None:
        """Return a whitespace-normalised annotation, or ``None`` when absent."""
        if node is None:
            return None
        return _normalize_ws(node_text(node, self.source))[:_MAX_TYPE_CHARS] or None

    def _parameters(self, node: Any, *, drop_receiver: bool) -> list[str]:
        """Return each parameter's source text, dropping ``self`` / ``cls`` for methods."""
        if node is None:
            return []
        parameters: list[str] = []
        first = True
        for child in named_children(node):
            if child.type in _PARAMETER_SKIP_TYPES:
                continue
            text = _normalize_ws(node_text(child, self.source))
            if not text:
                continue
            if first:
                first = False
                if drop_receiver and _parameter_name(child, self.source) in ("self", "cls"):
                    continue
            parameters.append(text[:_MAX_PARAMETER_CHARS])
        return parameters

    def _docstring(self, body: Any) -> tuple[str | None, tuple[int, int] | None]:
        """Return ``(docstring, statement_span)`` for a function or class body.

        The span is returned even when the text is empty so the body fingerprint can
        exclude the docstring statement either way.
        """
        if body is None or body.type != "block":
            return (None, None)
        for child in named_children(body):
            if child.type == "comment":
                continue
            if child.type != "expression_statement":
                return (None, None)
            inner = named_children(child)
            if not inner:
                return (None, None)
            text = _literal_string(inner[0], self.source)
            if text is None:
                return (None, None)
            cleaned = cleandoc(text).strip()
            return (cleaned[:_MAX_DOCSTRING_CHARS] or None, (child.start_byte, child.end_byte))
        return (None, None)

    # -- finalisation -------------------------------------------------------

    def _finalize_fingerprints(self) -> None:
        """Compute every ``body_fingerprint`` from the comment spans gathered en route."""
        spans = self._comment_spans
        spans.sort()
        starts = [start for start, _ in spans]

        for symbol, body, docstring_span in self._fingerprints:
            if body is None:
                continue
            body_start = body.start_byte
            body_end = body.end_byte
            if body_end <= body_start:
                symbol.body_fingerprint = content_hash(b"")
                continue

            excluded: list[tuple[int, int]] = []
            index = bisect_left(starts, body_start)
            while index < len(spans) and spans[index][0] < body_end:
                excluded.append(spans[index])
                index += 1
            if docstring_span is not None:
                excluded.append(docstring_span)
                excluded.sort()

            chunks: list[bytes] = []
            cursor = body_start
            for start, end in excluded:
                if start > cursor:
                    chunks.append(self.source[cursor : min(start, body_end)])
                cursor = max(cursor, min(end, body_end))
            if cursor < body_end:
                chunks.append(self.source[cursor:body_end])

            text = b"".join(chunks).decode("utf-8", "replace")
            symbol.body_fingerprint = content_hash(_normalize_ws(text).encode("utf-8"))

    def _finalize_exports(self) -> None:
        """Let a module-level ``__all__`` override the underscore export heuristic.

        ``__all__`` only ever names module-level objects, so nested symbols (methods,
        inner classes, closures) keep the underscore rule.
        """
        names = self._all_names
        if names is None:
            return
        for symbol in self._module_symbols:
            symbol.is_exported = symbol.name in names

    def _looks_like_test_module(self) -> bool:
        """True when the file imports a test framework and declares test-named symbols."""
        has_framework = False
        for imported in self.parsed.imports:
            root = imported.module.split(".", 1)[0]
            if root in _TEST_FRAMEWORK_MODULES:
                has_framework = True
                break
            if any(name.split(".", 1)[0] in _TEST_FRAMEWORK_MODULES for name, _ in imported.names):
                has_framework = True
                break
        if not has_framework:
            return False
        return any(
            symbol.name.startswith("test_")
            or (symbol.symbol_type in ("class", "enum") and symbol.name.startswith("Test"))
            for symbol in self.parsed.symbols
        )

    def _finalize_tests(self) -> None:
        """Flag test symbols, promoting the whole file when a framework is in use."""
        file_is_test = self.parsed.is_test or self._looks_like_test_module()
        self.parsed.is_test = file_is_test
        for symbol, class_name in self._test_candidates:
            symbol.is_test = self._is_test_symbol(symbol, class_name, file_is_test)

    def _is_test_symbol(
        self, symbol: ParsedSymbol, class_name: str | None, file_is_test: bool
    ) -> bool:
        """Decide whether one symbol is test code."""
        if any(_is_pytest_decorator(decorator) for decorator in symbol.decorators):
            return True
        if not file_is_test:
            return False
        if symbol.name.startswith("test_"):
            return True
        if symbol.symbol_type in ("class", "enum") and symbol.name.startswith("Test"):
            return True
        return bool(class_name and class_name.startswith("Test"))


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class PythonParser(LanguageParser):
    """Extracts symbols, imports, calls and inheritance from Python source.

    Everything is derived from the tree-sitter syntax tree — the analysed module is never
    imported or executed, so scanning a hostile repository is safe.

    What is produced:

    * **Symbols** — ``function`` / ``method`` (nested defs get dotted qualified names such
      as ``"MyClass.my_method"`` or ``"outer.inner"``), ``class``, ``enum`` (a class
      deriving from ``Enum`` / ``IntEnum`` / ``StrEnum`` / ``Flag``), ``property``
      (``@property``, ``@cached_property``, ``@x.setter``), ``constant`` (module- or
      class-level ``UPPER_SNAKE`` assignment), ``variable`` (any other module- or
      class-level assignment, including bare annotations such as a dataclass field) and
      ``type_alias`` (``X: TypeAlias = ...``, ``T = TypeVar(...)``, ``type X = ...``).
      Assignments inside function bodies are deliberately ignored. For a variable-like
      symbol ``return_type`` carries its declared annotation, so a changed field type is
      as visible to the diff engine as a changed function return type.
    * **Imports** — ``module`` never includes the leading dots of a relative import; the
      dot count lives in ``level`` and ``is_relative``, mirroring :class:`ast.ImportFrom`.
      Imports inside an ``if TYPE_CHECKING:`` block carry ``is_type_only=True``.
    * **Calls** — one entry per call site, with the innermost enclosing function, method or
      class in ``enclosing_qualified_name``. Unqualified calls to the builtins listed in
      :data:`PYTHON_BUILTINS` are skipped to keep the call graph signal-dense.
    * **Inheritance** — one edge per positional base class; ``Protocol``, ``ABC`` and names
      ending in ``Interface`` / ``Protocol`` are recorded as ``kind="implements"``.

    ``body_fingerprint`` is the SHA-256 of the symbol's body with comments and the
    docstring removed and whitespace runs collapsed, which is what lets the diff engine
    distinguish a signature change from a body change from a pure reformat.
    """

    language = "python"
    ts_language = "python"

    def _extract(self, tree: Any, source: bytes, path: str) -> ParsedFile:
        """Build a :class:`ParsedFile` from a tree-sitter Python tree.

        Args:
            tree: The ``tree_sitter.Tree`` produced for ``source``.
            source: The exact bytes the tree was parsed from.
            path: Repository-relative POSIX path (already normalised by the base class).

        Returns:
            A populated :class:`ParsedFile`. File-level metadata (``path``, ``language``,
            ``content_hash``, ``size_bytes``) is overwritten by the base class.
        """
        parsed = self.new_parsed_file(source, path)
        result = _PythonExtractor(tree, source, parsed).run()
        logger.debug(
            "parsed %s: %d symbols, %d imports, %d calls, %d inheritance edges",
            result.path,
            len(result.symbols),
            len(result.imports),
            len(result.calls),
            len(result.inheritance),
        )
        return result
