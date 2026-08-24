from __future__ import annotations

# TypeScript / TSX parser for the CodeLens analyzer.
#
# TypeScript is JavaScript plus a type layer, and this module is deliberately shaped the
# same way: `TypeScriptParser` subclasses `JavaScriptParser` and `_TypeScriptExtractor`
# subclasses `_JavaScriptExtractor`, adding *only* handlers for node types the TypeScript
# grammar introduces. Everything shared — functions, classes, arrow-function consts,
# imports, calls, JSX, React-component detection, docstrings, fingerprints — is inherited
# verbatim, so a fix in the JavaScript extractor lands in TypeScript for free.
#
# What TypeScript adds:
#
#   interface_declaration      -> "interface" (+ extends edges, + member signatures)
#   type_alias_declaration     -> "type_alias"
#   enum_declaration           -> "enum"
#   abstract_class_declaration -> "class"          (via `class_declaration_types`)
#   public_field_definition    -> "property"/"method" (via `field_definition_types`)
#   function_signature         -> "function"       (overload heads and `declare function`)
#   method_signature           -> "method"         (interface and `declare class` members)
#   property_signature         -> "property"       (interface members)
#   ambient_declaration        -> scope marked exported (`declare ...`)
#   internal_module / module   -> "module"         (`namespace X {}`)
#   constructor parameter properties -> "property" symbols on the owning class
#
# Two grammars are involved: `typescript` for `.ts` and `tsx` for `.tsx`, because `<T>`
# means a type assertion in one and a JSX element in the other. `TypeScriptParser(tsx=True)`
# selects the second; the registry constructs it that way for `.tsx` files.
import logging
from typing import Any

from ..models import ParsedSymbol
from .base import field, first_child_of_type, named_children, node_span, node_text
from .javascript_parser import _JavaScriptExtractor, JavaScriptParser

logger = logging.getLogger(__name__)

__all__ = ["TypeScriptParser"]

#: Child node types that turn a constructor parameter into a class property
#: (``constructor(private readonly svc: Svc)`` declares and assigns ``this.svc``).
_PARAMETER_PROPERTY_MODIFIERS: frozenset[str] = frozenset(
    {"accessibility_modifier", "readonly", "override"}
)

#: Parameter node types that can carry those modifiers.
_PARAMETER_TYPES: frozenset[str] = frozenset({"required_parameter", "optional_parameter"})

#: Bodies whose signature members become symbols. Inline object types (``{ id: string }``
#: used as an annotation) are excluded — their members are not addressable declarations.
_SIGNATURE_MEMBER_PARENTS: frozenset[str] = frozenset({"interface_body", "class_body"})

#: Node types that declare a nested namespace scope.
_MODULE_DECLARATION_TYPES: frozenset[str] = frozenset({"internal_module", "module"})


class _TypeScriptExtractor(_JavaScriptExtractor):
    """The JavaScript extractor plus the TypeScript-only declaration forms."""

    class_declaration_types = frozenset({"class_declaration", "abstract_class_declaration"})
    field_definition_types = frozenset({"field_definition", "public_field_definition"})

    def visit(self, node: Any, scope: Any) -> Any:
        """Dispatch TypeScript-only node types, delegating everything else upwards."""
        kind = node.type
        if kind == "interface_declaration":
            return self._visit_interface(node, scope)
        if kind == "type_alias_declaration":
            return self._visit_type_alias(node, scope)
        if kind == "enum_declaration":
            return self._visit_enum(node, scope)
        if kind == "function_signature":
            return self._visit_function_signature(node, scope)
        if kind in ("method_signature", "abstract_method_signature"):
            return self._visit_method_signature(node, scope)
        if kind == "property_signature":
            return self._visit_property_signature(node, scope)
        if kind == "ambient_declaration":
            return self._visit_ambient_declaration(node, scope)
        if kind in _MODULE_DECLARATION_TYPES:
            return self._visit_module_declaration(node, scope)
        return super().visit(node, scope)

    # -- type declarations -------------------------------------------------

    def _visit_interface(self, node: Any, scope: Any) -> Any:
        """``interface UserDto<T> extends BaseDto, Auditable { ... }``."""
        name = self._name_of(node)
        if not name:
            return scope
        qualified_name = self._qualify(scope.parent_qualified_name, name)
        body = field(node, "body")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="interface",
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
        self._collect_interface_heritage(node, qualified_name)
        return scope.__class__(
            parent_qualified_name=qualified_name,
            is_exported=scope.is_exported,
            in_function=scope.in_function,
        )

    def _collect_interface_heritage(self, node: Any, qualified_name: str) -> None:
        """Record ``interface A extends B, C`` as one ``extends`` edge per base."""
        clause = first_child_of_type(node, "extends_type_clause")
        if clause is None:
            return
        for base in named_children(clause):
            self._add_inheritance(qualified_name, base, "extends", clause)

    def _visit_type_alias(self, node: Any, scope: Any) -> Any:
        """``type Handler<T> = (input: T) => Promise<void>``."""
        name = self._name_of(node)
        if not name:
            return scope
        qualified_name = self._qualify(scope.parent_qualified_name, name)
        value = field(node, "value")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="type_alias",
                span=node_span(node),
                language=self.language,
                # The whole declaration is the signature: for a type alias the right-hand
                # side *is* the contract, and a change to it is a potential breaking change.
                signature=self._signature(node, None),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=[],
                parameters=[],
                return_type=None,
                is_exported=scope.is_exported,
                body_fingerprint=self._fingerprint(value),
            )
        )
        return scope

    def _visit_enum(self, node: Any, scope: Any) -> Any:
        """``enum Role { ... }`` and ``const enum Flags { ... }``."""
        name = self._name_of(node)
        if not name:
            return scope
        qualified_name = self._qualify(scope.parent_qualified_name, name)
        body = field(node, "body")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="enum",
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
        return scope.__class__(
            parent_qualified_name=qualified_name,
            is_exported=scope.is_exported,
            in_function=scope.in_function,
        )

    # -- signature-only declarations --------------------------------------

    def _visit_function_signature(self, node: Any, scope: Any) -> Any:
        """A bodyless ``function`` head: an overload signature or ``declare function``.

        Overload heads are added first and replaced by the implementation that follows,
        because :meth:`_add_symbol` prefers the entry that carries a body fingerprint.
        """
        name = self._name_of(node)
        if not name:
            return scope
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=self._qualify(scope.parent_qualified_name, name),
                symbol_type="function",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, None),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=self._decorators_for(node),
                parameters=self._parameters(node),
                return_type=self._return_type(node),
                is_exported=scope.is_exported,
                is_async=self._has_token(node, "async"),
                body_fingerprint=None,
            )
        )
        return scope

    def _visit_method_signature(self, node: Any, scope: Any) -> Any:
        """``greet(who: string): void`` inside an interface, or an abstract method."""
        parent = getattr(node, "parent", None)
        if parent is None or parent.type not in _SIGNATURE_MEMBER_PARENTS:
            return scope
        name = self._name_of(node)
        if not name:
            return scope
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=self._qualify(scope.parent_qualified_name, name),
                symbol_type="method",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, None),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=self._decorators_for(node),
                parameters=self._parameters(node),
                return_type=self._return_type(node),
                is_exported=scope.is_exported and not self._is_private_member(node, name),
                body_fingerprint=None,
            )
        )
        return scope

    def _visit_property_signature(self, node: Any, scope: Any) -> Any:
        """``id: T`` / ``onClick: () => void`` inside an interface body."""
        parent = getattr(node, "parent", None)
        if parent is None or parent.type != "interface_body":
            return scope
        name = self._name_of(node)
        if not name:
            return scope
        annotation = field(node, "type")
        inner = first_child_of_type(annotation, "function_type") if annotation is not None else None
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=self._qualify(scope.parent_qualified_name, name),
                symbol_type="method" if inner is not None else "property",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, None),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=self._decorators_for(node),
                parameters=self._parameters(inner) if inner is not None else [],
                return_type=self._annotation_text(annotation),
                is_exported=scope.is_exported,
                body_fingerprint=None,
            )
        )
        return scope

    # -- ambient and namespace scopes -------------------------------------

    def _visit_ambient_declaration(self, node: Any, scope: Any) -> Any:
        """``declare ...``: the declaration is still emitted, and counts as public API."""
        return scope.__class__(
            parent_qualified_name=scope.parent_qualified_name,
            is_exported=True,
            in_function=scope.in_function,
        )

    def _visit_module_declaration(self, node: Any, scope: Any) -> Any:
        """``namespace Legacy { ... }`` and ``declare module "ext" { ... }``.

        A named namespace becomes a ``module`` symbol and prefixes everything declared
        inside it (``Legacy.value``). ``declare module "ext"`` augments a *foreign* module,
        so it only opens an exported scope without introducing a local symbol.
        """
        name_node = field(node, "name")
        if name_node is None or name_node.type == "string":
            return scope.__class__(
                parent_qualified_name=scope.parent_qualified_name,
                is_exported=True,
                in_function=scope.in_function,
            )

        name = self._name_of(node)
        if not name:
            return scope
        qualified_name = self._qualify(scope.parent_qualified_name, name)
        body = field(node, "body")
        self._add_symbol(
            ParsedSymbol(
                name=name,
                qualified_name=qualified_name,
                symbol_type="module",
                span=node_span(node),
                language=self.language,
                signature=self._signature(node, body),
                parent_qualified_name=scope.parent_qualified_name,
                docstring=self._docstring(node),
                decorators=[],
                parameters=[],
                return_type=None,
                is_exported=scope.is_exported,
                body_fingerprint=self._fingerprint(body),
            )
        )
        return scope.__class__(
            parent_qualified_name=qualified_name,
            is_exported=scope.is_exported,
            in_function=scope.in_function,
        )

    # -- constructor parameter properties ---------------------------------

    def _collect_parameter_properties(self, method_node: Any, scope: Any) -> None:
        """Emit ``property`` symbols for ``constructor(private readonly svc: Svc)``.

        A modifier on a constructor parameter declares a class field in TypeScript, and
        NestJS-style dependency injection relies on it almost exclusively — without this
        the injected collaborators of every service would be invisible to the graph.
        """
        class_qualified_name = scope.parent_qualified_name
        if class_qualified_name is None:
            return
        parameters = field(method_node, "parameters")
        if parameters is None:
            return

        for parameter in named_children(parameters):
            if parameter.type not in _PARAMETER_TYPES:
                continue
            modifier = first_child_of_type(parameter, "accessibility_modifier")
            if not self._is_parameter_property(parameter):
                continue
            pattern = field(parameter, "pattern")
            if pattern is None or pattern.type != "identifier":
                continue
            name = node_text(pattern, self.source)
            if not name:
                continue
            visibility = node_text(modifier, self.source).strip() if modifier is not None else ""
            self._add_symbol(
                ParsedSymbol(
                    name=name,
                    qualified_name=self._qualify(class_qualified_name, name),
                    symbol_type="property",
                    span=node_span(parameter),
                    language=self.language,
                    signature=self._signature(parameter, None),
                    parent_qualified_name=class_qualified_name,
                    docstring=None,
                    decorators=self._decorators_for(parameter),
                    parameters=[],
                    return_type=self._annotation_text(field(parameter, "type")),
                    is_exported=scope.is_exported and visibility != "private",
                    body_fingerprint=None,
                )
            )

    def _is_parameter_property(self, parameter: Any) -> bool:
        """True when a constructor parameter carries an accessibility/readonly modifier."""
        for child in getattr(parameter, "children", None) or ():
            if child.type in _PARAMETER_PROPERTY_MODIFIERS:
                return True
        return False


class TypeScriptParser(JavaScriptParser):
    """Parses ``.ts`` / ``.mts`` / ``.cts`` (and, with ``tsx=True``, ``.tsx``) sources.

    Args:
        tsx: Select the ``tsx`` grammar instead of ``typescript``. Required for ``.tsx``
            files, where ``<T>`` is a JSX element rather than a type assertion.

    Example:
        >>> parser = TypeScriptParser()
        >>> source = b"export interface Repo<T> { find(id: string): Promise<T>; }\\n"
        >>> parsed = parser.parse(source, "src/repo.ts")
        >>> [(s.qualified_name, s.symbol_type) for s in parsed.symbols]
        [('Repo', 'interface'), ('Repo.find', 'method')]
    """

    language = "typescript"
    ts_language = "typescript"
    extractor_class: type[_JavaScriptExtractor] = _TypeScriptExtractor

    def __init__(self, tsx: bool = False) -> None:
        """Bind this parser instance to either the ``typescript`` or the ``tsx`` grammar."""
        self.tsx = bool(tsx)
        self.language = "tsx" if self.tsx else "typescript"
        self.ts_language = "tsx" if self.tsx else "typescript"
