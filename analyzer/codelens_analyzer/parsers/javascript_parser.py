from __future__ import annotations

# JavaScript / JSX parser for the CodeLens analyzer.
#
# The whole file is processed in a single iterative pre-order pass over the tree-sitter
# tree (`_JavaScriptExtractor.run`). One pass produces everything at once — symbols,
# imports, calls, inheritance — because every one of those needs the same piece of
# context: the qualified name of the declaration the node sits inside. Carrying that on
# the traversal stack is both cheaper and more accurate than re-deriving it afterwards
# from byte ranges.
#
# Two structural decisions are worth knowing before reading the code:
#
#   1. `_Scope` is threaded down the stack, never up. A node handler returns the scope its
#      *children* should see, so `export const fetchUser = async () => ...` marks the
#      declarator exported, and calls inside the arrow body are attributed to
#      `fetchUser` — no post-processing step, no span containment search.
#   2. TypeScript is not a fork. `TypeScriptParser` reuses this extractor and only adds
#      handlers for node types the TypeScript grammar introduces (see
#      `typescript_parser.py`); everything below is shared verbatim.
#
# Modern JS/TS declares most of its callables as `const x = () => {}` rather than
# `function x() {}`, so `variable_declarator` is a first-class symbol producer here, not
# an afterthought — missing it would lose the majority of symbols in a React or NestJS
# repository.
#
# Nothing in this module executes analysed code: it only reads bytes and syntax nodes.
import logging
import re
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
    walk,
)

logger = logging.getLogger(__name__)

__all__ = [
    "JS_BUILTINS",
    "JS_BUILTIN_CALLEES",
    "JS_BUILTIN_RECEIVERS",
    "JS_TEST_GLOBALS",
    "JavaScriptParser",
]

# ---------------------------------------------------------------------------
# Documented skip lists and limits
# ---------------------------------------------------------------------------

#: Receiver objects whose methods are language/runtime built-ins rather than repository
#: code. A call such as ``Object.freeze(x)`` or ``console.log(x)`` can never resolve to a
#: symbol in the analysed repository, so recording it would only inflate the call graph
#: and dilute fan-out metrics. Matching is done on the *root* identifier of the receiver
#: chain, so ``Object.keys(x).map(...)`` is skipped too.
JS_BUILTIN_RECEIVERS: frozenset[str] = frozenset(
    {"console", "JSON", "Math", "Object", "Array", "Promise"}
)

#: Bare (receiver-less) callees that are globals rather than repository symbols.
#: ``require`` is here because it is recorded as an *import*, not as a call, and ``super``
#: because the constructor delegation is already captured as an inheritance edge.
JS_BUILTIN_CALLEES: frozenset[str] = frozenset(
    {
        "require",
        "super",
        "setTimeout",
        "setInterval",
        "clearTimeout",
        "clearInterval",
        "parseInt",
        "parseFloat",
        "isNaN",
        "isFinite",
        "encodeURIComponent",
        "decodeURIComponent",
        "queueMicrotask",
        "structuredClone",
    }
)

#: The full documented built-in skip list (receivers + bare callees).
JS_BUILTINS: frozenset[str] = JS_BUILTIN_RECEIVERS | JS_BUILTIN_CALLEES

#: Globals injected by jest/vitest/mocha. Seeing one of these called marks the file as a
#: test file even when the framework is never imported (jest/vitest inject them).
JS_TEST_GLOBALS: frozenset[str] = frozenset(
    {"describe", "it", "test", "suite", "beforeEach", "afterEach", "beforeAll", "afterAll"}
)

#: Bare module names that only appear in test code.
_TEST_MODULES: frozenset[str] = frozenset(
    {
        "jest",
        "vitest",
        "mocha",
        "chai",
        "sinon",
        "jasmine",
        "ava",
        "tape",
        "supertest",
        "cypress",
        "enzyme",
        "react-test-renderer",
        "node:test",
        "@jest/globals",
        "@nestjs/testing",
    }
)

#: Module prefixes that only appear in test code.
_TEST_MODULE_PREFIXES: tuple[str, ...] = ("@testing-library/", "@playwright/", "@vitest/", "jest-")

#: Upper bounds that keep one pathological file (minified bundle, generated client) from
#: consuming a worker. Hitting one is recorded in ``ParsedFile.parse_errors``.
_MAX_SYMBOLS = 5000
_MAX_CALLS = 20000
_MAX_IMPORTS = 2000
_MAX_INHERITANCE = 500

#: Symbols beyond this count are stored without a ``body_fingerprint``: computing one
#: walks the body subtree, which turns quadratic on files with thousands of closures.
_MAX_FINGERPRINT_SYMBOLS = 2000

_MAX_SIGNATURE_CHARS = 400
_MAX_RAW_CHARS = 240
_MAX_DECORATOR_CHARS = 200
_MAX_RECEIVER_CHARS = 120
_MAX_NAME_CHARS = 200
_MAX_DOCSTRING_CHARS = 4000
_MAX_DOC_COMMENT_LINES = 40

# ---------------------------------------------------------------------------
# Node type groups
# ---------------------------------------------------------------------------

#: Named function declarations (``function f() {}`` / ``function* g() {}``).
_FUNCTION_DECLARATION_TYPES: frozenset[str] = frozenset(
    {"function_declaration", "generator_function_declaration"}
)

#: Expression forms that make a variable declarator a *function* rather than a value.
_FUNCTION_VALUE_TYPES: frozenset[str] = frozenset(
    {"arrow_function", "function_expression", "function", "generator_function"}
)

#: JSX nodes; their presence in a function body is what makes it a React component.
_JSX_NODE_TYPES: frozenset[str] = frozenset(
    {"jsx_element", "jsx_self_closing_element", "jsx_fragment"}
)

#: Only the *opening* tags are visited, so ``<UserCard>...</UserCard>`` yields exactly one
#: call, not one per tag.
_JSX_TAG_TYPES: frozenset[str] = frozenset({"jsx_opening_element", "jsx_self_closing_element"})

#: Containers in which a ``const``/``let``/``var`` is a real statement. Excludes
#: ``for_statement``, whose initialiser is a loop variable and not a module symbol.
_STATEMENT_CONTAINERS: frozenset[str] = frozenset(
    {
        "program",
        "statement_block",
        "export_statement",
        "ambient_declaration",
        "module",
        "internal_module",
        "switch_case",
        "switch_default",
    }
)

#: Wrappers whose leading comment documents the declaration nested inside them.
_DOC_LOOKUP_PARENTS: frozenset[str] = frozenset(
    {"export_statement", "ambient_declaration", "lexical_declaration", "variable_declaration"}
)

#: Expression wrappers that sit between a ``require(...)`` call and its binding, as in
#: ``const client = require("sdk").default``.
_REQUIRE_WRAPPERS: frozenset[str] = frozenset(
    {
        "member_expression",
        "await_expression",
        "parenthesized_expression",
        "as_expression",
        "non_null_expression",
    }
)

_WHITESPACE_RE = re.compile(r"\s+")
_UPPER_SNAKE_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*$")
_IDENTIFIER_HEAD_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def _collapse(text: str) -> str:
    """Collapse every run of whitespace to one space and strip the result."""
    return _WHITESPACE_RE.sub(" ", text).strip()


def _is_upper_snake(name: str) -> bool:
    """True for ``MAX_RETRIES`` / ``PORT`` style constant names."""
    return bool(_UPPER_SNAKE_RE.match(name))


def _is_pascal_case(name: str) -> bool:
    """True for ``UserCard``: an initial capital plus at least one lowercase letter.

    Requiring a lowercase letter keeps ``API``, ``MAX_RETRIES`` and other shouted
    constants out of React-component and JSX-usage detection.
    """
    if not name or not name[0].isupper():
        return False
    return any(character.islower() for character in name)


def _strip_quotes(text: str) -> str:
    """Remove the surrounding quotes (or backticks) from a string literal's text."""
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] in "\"'`" and stripped[-1] == stripped[0]:
        return stripped[1:-1]
    return stripped


def _relative_level(module: str) -> int:
    """Count the leading ``../`` hops in a relative module specifier.

    ``"./x"`` is level 0 (same directory), ``"../x"`` is 1, ``"../../pkg/thing"`` is 2.
    Non-relative specifiers are level 0.
    """
    if not module.startswith("."):
        return 0
    level = 0
    rest = module
    while rest.startswith("../"):
        level += 1
        rest = rest[3:]
    if rest == "..":
        level += 1
    return level


def _strip_signature_tail(text: str) -> str:
    """Drop the dangling operator left behind when a body is cut off a declaration.

    ``"const load = async () =>"`` becomes ``"const load = async ()"``.
    """
    cleaned = text.strip()
    for _ in range(4):
        candidate = cleaned
        for suffix in ("=>", "{", ";", ",", "="):
            if candidate.endswith(suffix):
                candidate = candidate[: -len(suffix)].strip()
                break
        if candidate == cleaned:
            break
        cleaned = candidate
    return cleaned


def _clean_jsdoc(raw: str) -> str:
    """Turn a ``/** ... */`` block into plain text, dropping the leading ``*`` gutter."""
    text = raw.strip()
    if text.startswith("/**"):
        text = text[3:]
    elif text.startswith("/*"):
        text = text[2:]
    if text.endswith("*/"):
        text = text[:-2]

    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("*"):
            stripped = stripped[1:]
            if stripped.startswith(" "):
                stripped = stripped[1:]
        lines.append(stripped.rstrip())

    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip()


def _clean_line_comment(raw: str) -> str:
    """Strip the leading ``//`` from one line comment."""
    text = raw.strip()
    if text.startswith("//"):
        text = text[2:]
    return text.strip()


def _receiver_root(receiver: str) -> str:
    """Return the leading identifier of a receiver chain (``Object`` in ``Object.keys(x)``)."""
    match = _IDENTIFIER_HEAD_RE.match(receiver.strip())
    return match.group(0) if match else ""


class _Scope(NamedTuple):
    """The context a node's children are visited with.

    Attributes:
        parent_qualified_name: Dotted name of the enclosing declaration, or ``None`` at
            module level. Doubles as ``ParsedCall.enclosing_qualified_name``.
        is_exported: Whether an ``export`` keyword covers declarations at this level.
        in_function: Whether the traversal is inside a function body, which suppresses
            symbols for ordinary local variables while keeping local *functions*.
    """

    parent_qualified_name: str | None = None
    is_exported: bool = False
    in_function: bool = False


# ---------------------------------------------------------------------------
# Extractor
# ---------------------------------------------------------------------------


class _JavaScriptExtractor:
    """Collects symbols, imports, calls and inheritance from one JavaScript tree.

    One instance handles exactly one file, so all mutable state lives here rather than on
    the (process-wide, shared) parser instance. Subclasses extend behaviour by overriding
    :meth:`visit` and the ``*_types`` class attributes.
    """

    #: Node types treated as class declarations (TypeScript adds ``abstract_class_declaration``).
    class_declaration_types: frozenset[str] = frozenset({"class_declaration"})

    #: Node types treated as class fields (TypeScript adds ``public_field_definition``).
    field_definition_types: frozenset[str] = frozenset({"field_definition"})

    def __init__(self, *, language: str, path: str, source: bytes, file: ParsedFile) -> None:
        """Bind the extractor to one file.

        Args:
            language: Analyzer language value recorded on every produced symbol.
            path: Repository-relative POSIX path, used only for log messages.
            source: The exact bytes the tree was parsed from.
            file: The :class:`ParsedFile` to populate in place.
        """
        self.language = language
        self.path = path
        self.source = source
        self.file = file
        self._symbol_index: dict[str, int] = {}
        self._exported_names: set[str] = set()
        self._pending_decorators: dict[tuple[int, int], list[str]] = {}
        self._seen_imports: set[tuple[str, int]] = set()
        self._saw_test_marker = False

    # -- traversal ---------------------------------------------------------

    def run(self, root: Any) -> None:
        """Walk the whole tree once, then apply the deferred file-level fixups."""
        stack: list[tuple[Any, _Scope]] = [(root, _Scope())]
        while stack:
            node, scope = stack.pop()
            try:
                child_scope = self.visit(node, scope)
            except Exception:
                # A single malformed subtree must never lose the rest of the file.
                logger.debug("visit failed for %s in %s", node.type, self.path, exc_info=True)
                child_scope = scope
            children = getattr(node, "children", None) or ()
            for child in reversed(list(children)):
                stack.append((child, child_scope))
        self.finalize()

    def visit(self, node: Any, scope: _Scope) -> _Scope:
        """Handle one node and return the scope its children must be visited with."""
        kind = node.type
        if kind in _FUNCTION_DECLARATION_TYPES:
            return self._visit_function_declaration(node, scope)
        if kind in self.class_declaration_types:
            return self._visit_class_declaration(node, scope)
        if kind == "variable_declarator":
            return self._visit_variable_declarator(node, scope)
        if kind == "method_definition":
            return self._visit_method_definition(node, scope)
        if kind in self.field_definition_types:
            return self._visit_field_definition(node, scope)
        if kind == "export_statement":
            return self._visit_export_statement(node, scope)
        if kind == "import_statement":
            self._visit_import_statement(node)
            return scope
        if kind == "call_expression":
            self._visit_call_expression(node, scope)
            return scope
        if kind == "new_expression":
            self._visit_new_expression(node, scope)
            return scope
        if kind in _JSX_TAG_TYPES:
            self._visit_jsx_tag(node, scope)
            return scope
        if kind == "assignment_expression":
            return self._visit_assignment_expression(node, scope)
        return scope

    def finalize(self) -> None:
        """Apply everything that can only be known once the whole file has been seen."""
        if self._saw_test_marker:
            self.file.is_test = True
        for symbol in self.file.symbols:
            if self.file.is_test:
                symbol.is_test = True
            if symbol.parent_qualified_name is None and symbol.name in self._exported_names:
                symbol.is_exported = True

    # -- declarations ------------------------------------------------------

    def _visit_function_declaration(self, node: Any, scope: _Scope) -> _Scope:
        """``function add(a, b) {}`` / ``function* gen() {}`` / ``async function main() {}``."""
        name = self._name_of(node) or "default"
        qualified_name = self._qualify(scope.parent_qualified_name, name)
        # Generator-ness needs no extra field: `_signature` starts at the `function`
        # keyword, so it renders as `function* gen()`.
        body = field(node, "body")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="function",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, body),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=self._decorators_for(node, name=name, body=body),
                parameters=self._parameters(node),
                return_type=self._return_type(node),
                is_exported=scope.is_exported,
                is_async=self._has_token(node, "async"),
                body_fingerprint=self._fingerprint(body),
            )
        )
        return _Scope(parent_qualified_name=qualified_name, is_exported=False, in_function=True)

    def _visit_class_declaration(self, node: Any, scope: _Scope) -> _Scope:
        """``class UserService extends BaseService {}`` and its TypeScript variants."""
        name = self._name_of(node) or "default"
        qualified_name = self._qualify(scope.parent_qualified_name, name)
        body = field(node, "body")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="class",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, body),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=self._decorators_for(node),
                parameters=[],
                return_type=None,
                is_exported=scope.is_exported,
                body_fingerprint=self._fingerprint(body),
            )
        )
        self._collect_class_heritage(node, qualified_name)
        # Members inherit the class's visibility: a method of an exported class is part of
        # the module's public surface, which is what breaking-change detection needs.
        return _Scope(
            parent_qualified_name=qualified_name,
            is_exported=scope.is_exported,
            in_function=scope.in_function,
        )

    def _visit_variable_declarator(self, node: Any, scope: _Scope) -> _Scope:
        """``const fetchUser = async () => {}``, ``const MAX = 5``, ``let counter = 0``.

        A declarator whose initialiser is an arrow function or a function expression is a
        *function* symbol — the dominant declaration style in modern JS/TS. Everything
        else is a ``constant`` (UPPER_SNAKE name or a frozen literal) or a ``variable``,
        and is only emitted at module/namespace level: locals inside function bodies would
        swamp the symbol table without adding call-graph value.
        """
        name_node = field(node, "name")
        if name_node is None or name_node.type != "identifier":
            return scope
        name = node_text(name_node, self.source)
        if not name:
            return scope

        declaration = getattr(node, "parent", None)
        kind = self._declaration_kind(declaration)
        qualified_name = self._qualify(scope.parent_qualified_name, name)
        value = field(node, "value")
        function_value = self._unwrap_function(value)

        if function_value is not None:
            body = field(function_value, "body")
            self._add_symbol(
                ParsedSymbol(
                    name=name,
                    qualified_name=qualified_name,
                    symbol_type="function",
                    span=node_span(node),
                    language=self.language,
                    signature=self._signature(node, body, prefix=kind),
                    parent_qualified_name=scope.parent_qualified_name,
                    docstring=self._docstring(node),
                    decorators=self._decorators_for(node, name=name, body=body),
                    parameters=self._parameters(function_value),
                    return_type=self._return_type(function_value),
                    is_exported=scope.is_exported,
                    is_async=self._has_token(function_value, "async"),
                    body_fingerprint=self._fingerprint(body),
                )
            )
            return _Scope(parent_qualified_name=qualified_name, is_exported=False, in_function=True)

        if scope.in_function or not self._is_statement_declaration(declaration):
            return scope

        is_constant = _is_upper_snake(name) or self._is_frozen_literal(value)
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="constant" if is_constant else "variable",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, None, prefix=kind),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=[],
                parameters=[],
                return_type=self._type_annotation(node),
                is_exported=scope.is_exported,
                body_fingerprint=self._fingerprint(value),
            )
        )
        return scope

    def _visit_method_definition(self, node: Any, scope: _Scope) -> _Scope:
        """``findAll() {}``, ``get name() {}``, ``static create() {}`` inside a class body.

        Object-literal methods share this node type but are deliberately skipped: their
        qualified name would depend on where the literal happens to be nested.
        """
        parent = getattr(node, "parent", None)
        if parent is None or parent.type != "class_body":
            return scope
        name = self._name_of(node)
        if not name:
            return scope

        qualified_name = self._qualify(scope.parent_qualified_name, name)
        body = field(node, "body")
        is_accessor = self._has_token(node, "get") or self._has_token(node, "set")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="property" if is_accessor else "method",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, body),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=self._decorators_for(node),
                parameters=self._parameters(node),
                return_type=self._return_type(node),
                is_exported=scope.is_exported and not self._is_private_member(node, name),
                is_async=self._has_token(node, "async"),
                body_fingerprint=self._fingerprint(body),
            )
        )
        if name == "constructor" and scope.parent_qualified_name is not None:
            self._collect_parameter_properties(node, scope)
        return _Scope(parent_qualified_name=qualified_name, is_exported=False, in_function=True)

    def _visit_field_definition(self, node: Any, scope: _Scope) -> _Scope:
        """A class field. Arrow-function fields are methods; everything else is a property."""
        parent = getattr(node, "parent", None)
        if parent is None or parent.type != "class_body":
            return scope
        name_node = field(node, "property") or field(node, "name")
        name = node_text(name_node, self.source) if name_node is not None else ""
        if not name:
            return scope

        qualified_name = self._qualify(scope.parent_qualified_name, name)
        value = field(node, "value")
        function_value = self._unwrap_function(value)
        body = field(function_value, "body") if function_value is not None else None
        is_exported = scope.is_exported and not self._is_private_member(node, name)
        is_async = function_value is not None and self._has_token(function_value, "async")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="method" if function_value is not None else "property",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, body),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=self._decorators_for(node, name=name, body=body),
                parameters=self._parameters(function_value) if function_value is not None else [],
                return_type=(
                    self._return_type(function_value)
                    if function_value is not None
                    else self._type_annotation(node)
                ),
                is_exported=is_exported,
                is_async=is_async,
                body_fingerprint=self._fingerprint(body if body is not None else value),
            )
        )
        if function_value is None:
            return scope
        return _Scope(parent_qualified_name=qualified_name, is_exported=False, in_function=True)

    def _visit_export_statement(self, node: Any, scope: _Scope) -> _Scope:
        """``export ...`` in all of its shapes.

        ``export { a } from "m"`` and ``export * from "m"`` are recorded as imports (they
        create a dependency on ``m``); ``export { a, b as c }`` only flags already-declared
        symbols, which is why the names are buffered and applied in :meth:`finalize` —
        the export clause may legally precede the declaration it names.
        """
        source_node = field(node, "source")
        if source_node is not None:
            self._record_reexport(node, source_node)
            return scope

        declaration = field(node, "declaration")
        if declaration is not None:
            decorators = self._decorator_texts(children_of_type(node, "decorator"))
            if decorators:
                key = (int(declaration.start_byte), int(declaration.end_byte))
                self._pending_decorators[key] = decorators
            return _Scope(
                parent_qualified_name=scope.parent_qualified_name,
                is_exported=True,
                in_function=scope.in_function,
            )

        clause = first_child_of_type(node, "export_clause")
        if clause is not None:
            for specifier in children_of_type(clause, "export_specifier"):
                exported = node_text(field(specifier, "name"), self.source)
                if exported:
                    self._exported_names.add(exported)
            return scope

        value = field(node, "value")
        if value is not None:
            self._visit_default_export_value(value, scope)
        return scope

    def _visit_default_export_value(self, value: Any, scope: _Scope) -> None:
        """``export default <expression>``.

        A named expression (``export default UserService``) flags the existing symbol; an
        anonymous function or arrow becomes a symbol literally named ``default``, so the
        module's public entry point still appears in the graph.
        """
        if value.type == "identifier":
            name = node_text(value, self.source)
            if name:
                self._exported_names.add(name)
            return
        function_value = self._unwrap_function(value)
        if function_value is None:
            return
        body = field(function_value, "body")
        self._add_symbol(
            ParsedSymbol(
                name="default",
                qualified_name=self._qualify(scope.parent_qualified_name, "default"),
                symbol_type="function",
                span=node_span(value),
                language=self.language,
                signature=self._signature(function_value, body, prefix="export default"),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=None,
                decorators=self._decorators_for(value, name="Default", body=body),
                parameters=self._parameters(function_value),
                return_type=self._return_type(function_value),
                is_exported=True,
                is_async=self._has_token(function_value, "async"),
                body_fingerprint=self._fingerprint(body),
            )
        )

    def _visit_assignment_expression(self, node: Any, scope: _Scope) -> _Scope:
        """CommonJS exports: ``module.exports = ...`` and ``exports.name = ...``."""
        left = field(node, "left")
        right = field(node, "right")
        if left is None or right is None or left.type != "member_expression":
            return scope
        target = _collapse(node_text(left, self.source))

        if target in ("module.exports", "exports"):
            if right.type == "identifier":
                self._exported_names.add(node_text(right, self.source))
            elif right.type == "object":
                self._collect_object_export_names(right)
            return scope

        if not (target.startswith("exports.") or target.startswith("module.exports.")):
            return scope
        name = target.rsplit(".", 1)[-1]
        if not name:
            return scope
        function_value = self._unwrap_function(right)
        if function_value is None:
            self._exported_names.add(name)
            return scope

        qualified_name = self._qualify(scope.parent_qualified_name, name)
        body = field(function_value, "body")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="function",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, body),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=self._decorators_for(node, name=name, body=body),
                parameters=self._parameters(function_value),
                return_type=self._return_type(function_value),
                is_exported=True,
                is_async=self._has_token(function_value, "async"),
                body_fingerprint=self._fingerprint(body),
            )
        )
        return _Scope(parent_qualified_name=qualified_name, is_exported=False, in_function=True)

    def _collect_object_export_names(self, obj: Any) -> None:
        """Record ``module.exports = { a, b: c }`` bindings as exported names."""
        for child in named_children(obj):
            if child.type == "shorthand_property_identifier":
                self._exported_names.add(node_text(child, self.source))
            elif child.type == "pair":
                value = field(child, "value")
                if value is not None and value.type == "identifier":
                    self._exported_names.add(node_text(value, self.source))

    def _collect_parameter_properties(self, method_node: Any, scope: _Scope) -> None:
        """Hook for TypeScript constructor parameter properties; a no-op in JavaScript."""
        return None

    # -- inheritance -------------------------------------------------------

    def _collect_class_heritage(self, node: Any, qualified_name: str) -> None:
        """Record ``extends`` / ``implements`` edges declared by a class."""
        heritage = first_child_of_type(node, "class_heritage")
        if heritage is None:
            return
        for child in named_children(heritage):
            if child.type == "extends_clause":
                value = field(child, "value") or first_child_of_type(
                    child, "identifier", "member_expression", "generic_type", "type_identifier"
                )
                self._add_inheritance(qualified_name, value, "extends", child)
            elif child.type == "implements_clause":
                for item in named_children(child):
                    self._add_inheritance(qualified_name, item, "implements", child)
            else:
                # Plain JavaScript: `class A extends B` puts the expression here directly.
                self._add_inheritance(qualified_name, child, "extends", heritage)

    def _add_inheritance(self, child_name: str, base: Any, kind: str, at: Any) -> None:
        """Append one :class:`ParsedInheritance` edge if ``base`` yields a usable name."""
        base_name = self._base_name(base)
        if not base_name:
            return
        if len(self.file.inheritance) >= _MAX_INHERITANCE:
            self._record_note("inheritance edge limit reached; remaining bases skipped")
            return
        self.file.inheritance.append(
            ParsedInheritance(
                child_qualified_name=child_name,
                base_name=base_name,
                kind=kind,
                line=node_span(at).start_line,
            )
        )

    def _base_name(self, node: Any) -> str:
        """Return the referenced type name, unwrapping generics and mixin calls."""
        if node is None:
            return ""
        if node.type == "generic_type":
            name = field(node, "name")
            if name is not None:
                return _collapse(node_text(name, self.source))[:_MAX_NAME_CHARS]
        if node.type == "call_expression":
            function_node = field(node, "function")
            if function_node is not None:
                return _collapse(node_text(function_node, self.source))[:_MAX_NAME_CHARS]
        return _collapse(node_text(node, self.source))[:_MAX_NAME_CHARS]

    # -- imports -----------------------------------------------------------

    def _visit_import_statement(self, node: Any) -> None:
        """``import`` in all of its ESM shapes, plus TypeScript's ``import x = require()``."""
        source_node = field(node, "source")
        if source_node is None:
            self._record_import_require_clause(node)
            return

        module = _strip_quotes(node_text(source_node, self.source))
        if not module:
            return
        is_type_only = self._has_token(node, "type")
        names: list[tuple[str, str | None]] = []
        alias: str | None = None

        clause = first_child_of_type(node, "import_clause")
        if clause is not None:
            for child in named_children(clause):
                if child.type == "identifier":
                    names.append(("default", node_text(child, self.source)))
                elif child.type == "namespace_import":
                    bound = first_child_of_type(child, "identifier")
                    bound_name = node_text(bound, self.source) if bound is not None else None
                    names.append(("*", bound_name))
                    alias = bound_name
                elif child.type == "named_imports":
                    for specifier in children_of_type(child, "import_specifier"):
                        if self._has_token(specifier, "type"):
                            is_type_only = True
                        imported = node_text(field(specifier, "name"), self.source)
                        alias_node = field(specifier, "alias")
                        local = node_text(alias_node, self.source) if alias_node is not None else None
                        if imported:
                            names.append((imported, local))

        self._add_import(node, module, names, alias=alias, is_type_only=is_type_only)

    def _record_import_require_clause(self, node: Any) -> None:
        """TypeScript's ``import legacy = require("legacy")`` binding form."""
        clause = first_child_of_type(node, "import_require_clause")
        if clause is None:
            return
        source_node = field(clause, "source")
        if source_node is None:
            return
        module = _strip_quotes(node_text(source_node, self.source))
        if not module:
            return
        bound = first_child_of_type(clause, "identifier")
        bound_name = node_text(bound, self.source) if bound is not None else None
        self._add_import(node, module, [("*", bound_name)], alias=bound_name)

    def _record_reexport(self, node: Any, source_node: Any) -> None:
        """``export { a } from "m"`` / ``export * from "m"`` — a dependency on ``m``."""
        module = _strip_quotes(node_text(source_node, self.source))
        if not module:
            return
        names: list[tuple[str, str | None]] = []
        clause = first_child_of_type(node, "export_clause")
        if clause is not None:
            for specifier in children_of_type(clause, "export_specifier"):
                exported = node_text(field(specifier, "name"), self.source)
                alias_node = field(specifier, "alias")
                local = node_text(alias_node, self.source) if alias_node is not None else None
                if exported:
                    names.append((exported, local))
        else:
            namespace = first_child_of_type(node, "namespace_export")
            bound = first_child_of_type(namespace, "identifier") if namespace is not None else None
            names.append(("*", node_text(bound, self.source) if bound is not None else None))
        self._add_import(node, module, names, is_type_only=self._has_token(node, "type"))

    def _record_require(self, call_node: Any) -> None:
        """CommonJS ``const x = require("m")`` / ``const { a } = require("m")``.

        A whole-module binding is reported as ``[("*", "x")]`` with ``alias="x"`` — the
        CommonJS equivalent of ``import * as x``; destructuring yields one ``(name, alias)``
        pair per property, matching ``import { a as b }``.
        """
        module = self._string_argument(call_node)
        if module is None:
            return
        names: list[tuple[str, str | None]] = []
        alias: str | None = None

        declarator = self._binding_declarator(call_node)
        if declarator is not None:
            target = field(declarator, "name")
            if target is not None and target.type == "identifier":
                alias = node_text(target, self.source)
                names.append(("*", alias))
            elif target is not None and target.type == "object_pattern":
                for child in named_children(target):
                    if child.type == "shorthand_property_identifier_pattern":
                        names.append((node_text(child, self.source), None))
                    elif child.type == "pair_pattern":
                        key = node_text(field(child, "key"), self.source)
                        value_node = field(child, "value")
                        local = (
                            node_text(value_node, self.source) if value_node is not None else None
                        )
                        if key:
                            names.append((key, local))
        self._add_import(call_node, module, names, alias=alias)

    def _record_dynamic_import(self, call_node: Any) -> None:
        """``await import("./route")`` when the specifier is a literal string."""
        module = self._string_argument(call_node)
        if module is None:
            return
        self._add_import(call_node, module, [])

    def _add_import(
        self,
        node: Any,
        module: str,
        names: list[tuple[str, str | None]],
        *,
        alias: str | None = None,
        is_type_only: bool = False,
    ) -> None:
        """Append a :class:`ParsedImport`, de-duplicated per (module, line)."""
        line = node_span(node).start_line
        key = (module, line)
        if key in self._seen_imports:
            return
        if len(self.file.imports) >= _MAX_IMPORTS:
            self._record_note("import limit reached; remaining imports skipped")
            return
        self._seen_imports.add(key)
        if module in _TEST_MODULES or module.startswith(_TEST_MODULE_PREFIXES):
            self._saw_test_marker = True
        self.file.imports.append(
            ParsedImport(
                module=module,
                names=names,
                alias=alias,
                is_relative=module.startswith("."),
                level=_relative_level(module),
                line=line,
                raw=_collapse(node_text(node, self.source))[:_MAX_RAW_CHARS],
                is_type_only=is_type_only,
            )
        )

    def _string_argument(self, call_node: Any) -> str | None:
        """Return the first argument of a call when it is a plain string literal."""
        arguments = field(call_node, "arguments")
        if arguments is None:
            return None
        for child in named_children(arguments):
            if child.type == "string":
                text = _strip_quotes(node_text(child, self.source))
                return text or None
            return None
        return None

    def _binding_declarator(self, call_node: Any) -> Any | None:
        """Walk out of wrapper expressions to the ``variable_declarator`` binding a call."""
        current = getattr(call_node, "parent", None)
        for _ in range(6):
            if current is None:
                return None
            if current.type == "variable_declarator":
                return current
            if current.type not in _REQUIRE_WRAPPERS:
                return None
            current = getattr(current, "parent", None)
        return None

    # -- calls -------------------------------------------------------------

    def _visit_call_expression(self, node: Any, scope: _Scope) -> None:
        """Every ``f()``, ``obj.m()``, ``obj?.m?.()`` and tagged template literal."""
        function_node = field(node, "function")
        if function_node is None:
            return
        if function_node.type == "import":
            self._record_dynamic_import(node)
            return

        callee, receiver, is_method = self._callee_parts(function_node)
        if not callee:
            return
        if callee == "require" and receiver is None:
            self._record_require(node)
            return
        if receiver is None and callee in JS_TEST_GLOBALS:
            self._saw_test_marker = True
        elif receiver is not None and _receiver_root(receiver) in JS_TEST_GLOBALS:
            self._saw_test_marker = True
        if self._is_builtin(callee, receiver):
            return
        self._add_call(
            ParsedCall(
                callee=callee,
                receiver=receiver,
                enclosing_qualified_name=scope.parent_qualified_name,
                line=node_span(node).start_line,
                argument_count=self._argument_count(field(node, "arguments")),
                is_method=is_method,
            )
        )

    def _visit_new_expression(self, node: Any, scope: _Scope) -> None:
        """``new UserService(client)`` — a construction edge, never a method call."""
        constructor = field(node, "constructor")
        if constructor is None:
            return
        callee, receiver, _ = self._callee_parts(constructor)
        if not callee or self._is_builtin(callee, receiver):
            return
        self._add_call(
            ParsedCall(
                callee=callee,
                receiver=receiver,
                enclosing_qualified_name=scope.parent_qualified_name,
                line=node_span(node).start_line,
                argument_count=self._argument_count(field(node, "arguments")),
                is_method=False,
            )
        )

    def _visit_jsx_tag(self, node: Any, scope: _Scope) -> None:
        """Record ``<UserCard />`` as a call to ``UserCard``.

        This is the hook the frontend-impact feature depends on: when a component changes,
        its consumers are found by looking for CALLS edges pointing at it, exactly as for
        an ordinary function. A JSX element is a component invocation, so it is emitted as
        a :class:`ParsedCall` with ``is_method=False`` and ``argument_count`` set to the
        number of props.

        Only PascalCase tags are recorded — lowercase tags (``<div>``, ``<span>``) are host
        elements, not repository symbols — and only *opening* tags are visited, so a paired
        element yields one call rather than two.
        """
        name_node = field(node, "name")
        if name_node is None:
            return

        receiver: str | None = None
        if name_node.type == "identifier":
            component = node_text(name_node, self.source)
        elif name_node.type in ("member_expression", "nested_identifier"):
            property_node = field(name_node, "property") or field(name_node, "name")
            component = node_text(property_node, self.source) if property_node is not None else ""
            object_node = field(name_node, "object") or field(name_node, "module")
            if object_node is not None:
                receiver = _collapse(node_text(object_node, self.source))[:_MAX_RECEIVER_CHARS]
        else:
            return

        if not _is_pascal_case(component):
            return
        self._add_call(
            ParsedCall(
                callee=component,
                receiver=receiver,
                enclosing_qualified_name=scope.parent_qualified_name,
                line=node_span(node).start_line,
                argument_count=len(children_of_type(node, "jsx_attribute")),
                is_method=False,
            )
        )

    def _callee_parts(self, function_node: Any) -> tuple[str, str | None, bool]:
        """Split a callee expression into ``(callee, receiver, is_method)``."""
        node = function_node
        for _ in range(4):
            if node is None:
                return ("", None, False)
            kind = node.type
            if kind == "identifier":
                return (node_text(node, self.source), None, False)
            if kind == "member_expression":
                property_node = field(node, "property")
                callee = node_text(property_node, self.source) if property_node is not None else ""
                object_node = field(node, "object")
                receiver = (
                    _collapse(node_text(object_node, self.source))[:_MAX_RECEIVER_CHARS]
                    if object_node is not None
                    else None
                )
                return (callee, receiver or None, True)
            if kind == "super":
                return ("super", None, False)
            if kind == "parenthesized_expression":
                children = named_children(node)
                node = children[0] if children else None
                continue
            return ("", None, False)
        return ("", None, False)

    def _is_builtin(self, callee: str, receiver: str | None) -> bool:
        """True when a call targets a documented runtime built-in (see :data:`JS_BUILTINS`)."""
        if receiver:
            return _receiver_root(receiver) in JS_BUILTIN_RECEIVERS
        return callee in JS_BUILTIN_CALLEES

    def _argument_count(self, arguments: Any) -> int:
        """Count call arguments, treating a tagged template as ``strings + substitutions``."""
        if arguments is None:
            return 0
        if arguments.type == "template_string":
            return 1 + len(children_of_type(arguments, "template_substitution"))
        return sum(1 for child in named_children(arguments) if child.type != "comment")

    def _add_call(self, call: ParsedCall) -> None:
        """Append a call site, respecting the per-file cap."""
        if len(self.file.calls) >= _MAX_CALLS:
            self._record_note("call limit reached; remaining call sites skipped")
            return
        self.file.calls.append(call)

    # -- symbol helpers ----------------------------------------------------

    def _add_symbol(self, symbol: ParsedSymbol) -> None:
        """Append a symbol, keeping one entry per qualified name.

        Overload signatures (``function f(x: string): string;``) carry no body and are
        therefore replaced by the implementation that follows them; a getter is *not*
        replaced by its matching setter, since both already describe the same property.
        """
        existing_index = self._symbol_index.get(symbol.qualified_name)
        if existing_index is not None:
            existing = self.file.symbols[existing_index]
            if existing.body_fingerprint is None and symbol.body_fingerprint is not None:
                self.file.symbols[existing_index] = symbol
            return
        if len(self.file.symbols) >= _MAX_SYMBOLS:
            self._record_note("symbol limit reached; remaining declarations skipped")
            return
        self._symbol_index[symbol.qualified_name] = len(self.file.symbols)
        self.file.symbols.append(symbol)

    def _qualify(self, parent_qualified_name: str | None, name: str) -> str:
        """Join a parent qualified name and a member name with a dot."""
        if not parent_qualified_name:
            return name
        return f"{parent_qualified_name}.{name}"

    def _name_of(self, node: Any) -> str:
        """Return the text of a node's ``name`` field."""
        name_node = field(node, "name")
        if name_node is None:
            return ""
        return _collapse(node_text(name_node, self.source))[:_MAX_NAME_CHARS]

    def _has_token(self, node: Any, token: str) -> bool:
        """True when ``node`` has a direct child of type ``token`` (``async``, ``get``, ...)."""
        if node is None:
            return False
        for child in getattr(node, "children", None) or ():
            if child.type == token:
                return True
        return False

    def _unwrap_function(self, value: Any) -> Any | None:
        """Return the function expression behind a declarator value, or ``None``."""
        if value is None:
            return None
        if value.type in _FUNCTION_VALUE_TYPES:
            return value
        return None

    def _is_frozen_literal(self, value: Any) -> bool:
        """True for ``Object.freeze({...})`` and TypeScript's ``{...} as const``."""
        if value is None:
            return False
        if value.type == "as_expression":
            return self._has_token(value, "const")
        if value.type == "call_expression":
            function_node = field(value, "function")
            if function_node is not None:
                return _collapse(node_text(function_node, self.source)) == "Object.freeze"
        return False

    def _is_statement_declaration(self, declaration: Any) -> bool:
        """True when a ``const``/``let``/``var`` is a statement, not a loop initialiser."""
        if declaration is None:
            return False
        container = getattr(declaration, "parent", None)
        return container is not None and container.type in _STATEMENT_CONTAINERS

    def _declaration_kind(self, declaration: Any) -> str:
        """Return ``"const"``, ``"let"`` or ``"var"`` for a variable declaration."""
        if declaration is None:
            return "const"
        kind_node = field(declaration, "kind")
        if kind_node is not None:
            text = node_text(kind_node, self.source).strip()
            if text:
                return text
        if declaration.type == "variable_declaration":
            return "var"
        return "const"

    def _is_private_member(self, node: Any, name: str) -> bool:
        """True for ``#private`` fields and TypeScript ``private`` members."""
        if name.startswith("#"):
            return True
        modifier = first_child_of_type(node, "accessibility_modifier")
        if modifier is None:
            return False
        return node_text(modifier, self.source).strip() == "private"

    def _declaration_start(self, node: Any) -> int:
        """Byte offset of a declaration's first non-decorator, non-comment token."""
        for child in getattr(node, "children", None) or ():
            if child.type in ("decorator", "comment"):
                continue
            return int(child.start_byte)
        return int(node.start_byte)

    def _signature(self, node: Any, body: Any | None, prefix: str = "") -> str | None:
        """Render a normalised one-line signature for a declaration.

        The text runs from the declaration's first real token up to the start of its body,
        so generics, parameter types, accessibility modifiers and return annotations are
        preserved exactly as written while the implementation is excluded.
        """
        start = self._declaration_start(node)
        end = int(body.start_byte) if body is not None else int(node.end_byte)
        if end <= start:
            end = int(node.end_byte)
        raw = self.source[start:end].decode("utf-8", "replace")
        text = _strip_signature_tail(_collapse(raw))
        if prefix:
            text = f"{prefix} {text}".strip()
        text = text[:_MAX_SIGNATURE_CHARS].strip()
        return text or None

    def _parameters(self, node: Any) -> list[str]:
        """Return the normalised source text of each declared parameter."""
        if node is None:
            return []
        parameters = field(node, "parameters")
        if parameters is None:
            return []
        return [
            _collapse(node_text(child, self.source))[:_MAX_NAME_CHARS]
            for child in named_children(parameters)
            if child.type != "comment"
        ]

    def _return_type(self, node: Any) -> str | None:
        """Return the declared return type without its leading colon (TypeScript only)."""
        if node is None:
            return None
        annotation = field(node, "return_type")
        return self._annotation_text(annotation)

    def _type_annotation(self, node: Any) -> str | None:
        """Return a declarator's ``: Type`` annotation without the colon."""
        if node is None:
            return None
        return self._annotation_text(field(node, "type"))

    def _annotation_text(self, annotation: Any) -> str | None:
        """Normalise a ``type_annotation`` node into bare type text."""
        if annotation is None:
            return None
        text = _collapse(node_text(annotation, self.source))
        if text.startswith(":"):
            text = text[1:].strip()
        text = text[:_MAX_NAME_CHARS]
        return text or None

    def _decorators_for(
        self, node: Any, *, name: str | None = None, body: Any | None = None
    ) -> list[str]:
        """Collect decorator texts, plus the synthetic ``react-component`` marker.

        Decorators reach a declaration two different ways: as children of the node (the
        JavaScript grammar, and TypeScript class declarations) or as preceding siblings
        (TypeScript class bodies). Both are gathered, in source order, and NestJS endpoint
        detection downstream reads them verbatim (``@Get(':id')``).
        """
        collected: list[str] = []

        preceding: list[Any] = []
        sibling = getattr(node, "prev_sibling", None)
        while sibling is not None and sibling.type in ("decorator", "comment"):
            if sibling.type == "decorator":
                preceding.append(sibling)
            sibling = getattr(sibling, "prev_sibling", None)
        collected.extend(self._decorator_texts(reversed(preceding)))
        collected.extend(self._decorator_texts(children_of_type(node, "decorator")))
        collected.extend(
            self._pending_decorators.pop((int(node.start_byte), int(node.end_byte)), [])
        )

        result: list[str] = []
        for text in collected:
            if text not in result:
                result.append(text)
        if name and _is_pascal_case(name) and self._contains_jsx(body):
            # A PascalCase function returning JSX is a React component. Keeping the symbol
            # type as "function" preserves call-graph semantics; the marker lets the UI
            # badge it and lets the frontend-impact feature treat it as a component.
            result.append("react-component")
        return result

    def _decorator_texts(self, nodes: Any) -> list[str]:
        """Normalise decorator nodes into ``@Name(args)`` strings."""
        return [
            _collapse(node_text(node, self.source))[:_MAX_DECORATOR_CHARS]
            for node in nodes
            if node is not None
        ]

    def _contains_jsx(self, node: Any) -> bool:
        """True when a subtree contains any JSX element or fragment."""
        if node is None:
            return False
        for child in walk(node):
            if child.type in _JSX_NODE_TYPES:
                return True
        return False

    def _docstring(self, node: Any) -> str | None:
        """Return the leading JSDoc block (or ``//`` run) documenting a declaration."""
        current = node
        for _ in range(4):
            if current is None:
                return None
            comment = self._preceding_comment(current)
            if comment:
                return comment[:_MAX_DOCSTRING_CHARS]
            parent = getattr(current, "parent", None)
            if parent is None or parent.type not in _DOC_LOOKUP_PARENTS:
                return None
            current = parent
        return None

    def _preceding_comment(self, node: Any) -> str | None:
        """Read the comment immediately above ``node``, skipping any decorators."""
        sibling = getattr(node, "prev_sibling", None)
        while sibling is not None and sibling.type == "decorator":
            sibling = getattr(sibling, "prev_sibling", None)
        if sibling is None or sibling.type != "comment":
            return None
        if node_span(node).start_line - node_span(sibling).end_line > 1:
            return None

        text = node_text(sibling, self.source)
        if text.startswith("/*"):
            return _clean_jsdoc(text) if text.startswith("/**") else None
        if not text.startswith("//"):
            return None

        lines: list[str] = []
        current = sibling
        previous_line = node_span(sibling).end_line + 1
        while current is not None and len(lines) < _MAX_DOC_COMMENT_LINES:
            if current.type != "comment":
                break
            raw = node_text(current, self.source)
            if not raw.startswith("//"):
                break
            span = node_span(current)
            if previous_line - span.end_line > 1:
                break
            lines.append(_clean_line_comment(raw))
            previous_line = span.start_line
            current = getattr(current, "prev_sibling", None)
        return "\n".join(reversed(lines)).strip() or None

    def _fingerprint(self, body: Any) -> str | None:
        """Hash a declaration body with comments removed and whitespace collapsed.

        Two revisions of a function whose only differences are formatting or comments
        produce the same fingerprint, so the diff stage can tell a real behaviour change
        from a reflow.
        """
        if body is None:
            return None
        if len(self.file.symbols) >= _MAX_FINGERPRINT_SYMBOLS:
            return None
        start = int(body.start_byte)
        end = int(body.end_byte)
        if end <= start:
            return None

        chunks: list[bytes] = []
        cursor = start
        for node in walk(body):
            if node.type != "comment":
                continue
            comment_start = max(start, int(node.start_byte))
            comment_end = min(end, int(node.end_byte))
            if comment_end <= cursor:
                continue
            if comment_start > cursor:
                chunks.append(self.source[cursor:comment_start])
            cursor = comment_end
        if cursor < end:
            chunks.append(self.source[cursor:end])

        text = b"".join(chunks).decode("utf-8", "replace")
        normalized = _collapse(text)
        if not normalized:
            return None
        return content_hash(normalized.encode("utf-8"))

    def _record_note(self, message: str) -> None:
        """Add a one-off note to ``ParsedFile.parse_errors``."""
        if message in self.file.parse_errors:
            return
        if len(self.file.parse_errors) >= MAX_PARSE_ERRORS:
            return
        self.file.parse_errors.append(message)
        logger.debug("%s: %s", self.path, message)


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class JavaScriptParser(LanguageParser):
    """Parses ``.js`` / ``.mjs`` / ``.cjs`` / ``.jsx`` sources with the JavaScript grammar.

    The JavaScript grammar accepts JSX, so ``.jsx`` files use this parser too; the registry
    hands back an instance whose ``language`` reports ``"jsx"`` while the grammar stays
    ``"javascript"``.

    Example:
        >>> from codelens_analyzer.parsers import get_parser
        >>> parser = get_parser("javascript")
        >>> parsed = parser.parse(b"export const add = (a, b) => a + b;\\n", "src/math.js")
        >>> [(s.name, s.symbol_type, s.is_exported) for s in parsed.symbols]
        [('add', 'function', True)]
    """

    language = "javascript"
    ts_language = "javascript"

    #: Extractor implementation; ``TypeScriptParser`` swaps in the TypeScript-aware one.
    extractor_class: type[_JavaScriptExtractor] = _JavaScriptExtractor

    def _extract(self, tree: Any, source: bytes, path: str) -> ParsedFile:
        """Populate a :class:`ParsedFile` from a parsed JavaScript/JSX tree."""
        parsed = self.new_parsed_file(source, path)
        root = getattr(tree, "root_node", None)
        if root is None:
            return parsed
        extractor = self.extractor_class(
            language=self.language, path=parsed.path, source=source, file=parsed
        )
        extractor.run(root)
        return parsed
