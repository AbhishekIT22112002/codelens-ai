from __future__ import annotations

# Per-symbol complexity metrics computed directly from tree-sitter syntax trees.
#
# Four independent measures are produced, because each one catches a different kind of
# risky code and the risk engine weighs them separately:
#
#   * cyclomatic complexity  — how many independent paths run through the symbol
#   * cognitive complexity   — how hard the symbol is for a human to follow (Sonar rules)
#   * max nesting depth      — the "arrow anti-pattern" detector
#   * maintainability index  — a single 0..100 roll-up of Halstead volume, cyclomatic
#                              complexity, size and documentation density
#
# Every function is defensive: an unknown language, a missing grammar, a ``None`` node or
# a tree that does not match the symbols the parser reported degrades to a neutral value
# instead of raising. `compute_symbol_metrics` in particular must never abort an indexing
# run — it returns whatever it managed to compute.
#
# Nested function definitions are *never* descended into. Each nested function is its own
# symbol with its own row in ``symbol_metrics``, so counting its branches again in the
# enclosing symbol would double-charge the same code.
import logging
import math
from typing import TYPE_CHECKING, Any

from ..models import ParsedSymbol, SymbolMetrics, node_id
from ..parsers.base import (
    children_of_type,
    field,
    first_child_of_type,
    named_children,
    node_span,
    node_text,
    walk,
)
from .loc import comment_ratio as loc_comment_ratio
from .loc import loc_for_span

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..parsers.base import ParseOutput

logger = logging.getLogger(__name__)

__all__ = [
    "COMPLEXITY_GRADE_BANDS",
    "DECISION_NODE_TYPES",
    "DEFINITION_NODE_TYPES",
    "NESTED_FUNCTION_TYPES",
    "NESTING_NODE_TYPES",
    "cognitive_complexity",
    "complexity_grade",
    "compute_symbol_metrics",
    "count_parameters",
    "cyclomatic_complexity",
    "halstead_volume",
    "maintainability_index",
    "max_nesting_depth",
]

#: Hard cap on recursion while computing cognitive complexity. Hand-written code never
#: comes close; minified or generated bundles can, and blowing the interpreter's recursion
#: limit mid-scan is not an acceptable failure mode.
_MAX_AST_DEPTH = 240

#: Convenience spellings accepted wherever a language value is expected.
_LANGUAGE_ALIASES: dict[str, str] = {
    "py": "python",
    "python3": "python",
    "js": "javascript",
    "mjs": "javascript",
    "cjs": "javascript",
    "node": "javascript",
    "ts": "typescript",
    "mts": "typescript",
    "cts": "typescript",
    "javascriptreact": "jsx",
    "typescriptreact": "tsx",
}


def _normalise(language: str | None) -> str:
    """Return the canonical analyzer language value for ``language``."""
    key = (language or "").strip().lower().lstrip(".")
    return _LANGUAGE_ALIASES.get(key, key)


# ---------------------------------------------------------------------------
# Node-type tables
# ---------------------------------------------------------------------------

#: Python nodes that add one independent path.
#:
#: ``if_clause`` is the ``if`` of a comprehension. ``with_statement`` is deliberately
#: absent: a context manager is not a branch.
_PYTHON_DECISIONS: frozenset[str] = frozenset(
    {
        "if_statement",
        "elif_clause",
        "while_statement",
        "for_statement",
        "except_clause",
        "except_group_clause",
        "case_clause",
        "conditional_expression",
        "boolean_operator",
        "assert_statement",
        "if_clause",
    }
)

#: JavaScript/TypeScript/TSX nodes that add one independent path.
#:
#: ``binary_expression`` only counts when its operator is ``&&``, ``||`` or ``??`` — see
#: :func:`_is_decision`. ``switch_default`` is absent (a default arm adds no new path).
_JS_DECISIONS: frozenset[str] = frozenset(
    {
        "if_statement",
        "while_statement",
        "do_statement",
        "for_statement",
        "for_in_statement",
        "for_of_statement",
        "catch_clause",
        "switch_case",
        "ternary_expression",
        "conditional_expression",
        "binary_expression",
    }
)

#: Language value -> the node types that add a decision point.
DECISION_NODE_TYPES: dict[str, frozenset[str]] = {
    "python": _PYTHON_DECISIONS,
    "javascript": _JS_DECISIONS,
    "jsx": _JS_DECISIONS,
    "typescript": _JS_DECISIONS,
    "tsx": _JS_DECISIONS,
}

_PYTHON_NESTED_FUNCTIONS: frozenset[str] = frozenset({"function_definition", "class_definition"})

_JS_NESTED_FUNCTIONS: frozenset[str] = frozenset(
    {
        "function_declaration",
        "function_expression",
        "function",
        "arrow_function",
        "generator_function",
        "generator_function_declaration",
        "method_definition",
        "class_declaration",
        "class",
        "abstract_class_declaration",
    }
)

#: Language value -> node types whose *bodies* are excluded from the enclosing symbol's
#: score, because they are separate symbols with their own metrics.
NESTED_FUNCTION_TYPES: dict[str, frozenset[str]] = {
    "python": _PYTHON_NESTED_FUNCTIONS,
    "javascript": _JS_NESTED_FUNCTIONS,
    "jsx": _JS_NESTED_FUNCTIONS,
    "typescript": _JS_NESTED_FUNCTIONS,
    "tsx": _JS_NESTED_FUNCTIONS,
}

#: Blocks that add one level of indentation-style nesting. ``elif``/``else`` clauses are
#: absent so an if/elif/else chain stays at depth 1, and ``except``/``case`` clauses are
#: absent because their ``try``/``match`` parent already counted.
_PYTHON_NESTING: frozenset[str] = frozenset(
    {
        "if_statement",
        "for_statement",
        "while_statement",
        "with_statement",
        "try_statement",
        "match_statement",
    }
)

_JS_NESTING: frozenset[str] = frozenset(
    {
        "if_statement",
        "for_statement",
        "for_in_statement",
        "for_of_statement",
        "while_statement",
        "do_statement",
        "try_statement",
        "switch_statement",
    }
)

#: Language value -> node types that add one level of nesting depth.
NESTING_NODE_TYPES: dict[str, frozenset[str]] = {
    "python": _PYTHON_NESTING,
    "javascript": _JS_NESTING,
    "jsx": _JS_NESTING,
    "typescript": _JS_NESTING,
    "tsx": _JS_NESTING,
}

_PYTHON_DEFINITIONS: frozenset[str] = frozenset(
    {"function_definition", "class_definition", "decorated_definition", "lambda"}
)

_JS_DEFINITIONS: frozenset[str] = frozenset(
    {
        "function_declaration",
        "function_expression",
        "function",
        "arrow_function",
        "generator_function",
        "generator_function_declaration",
        "method_definition",
        "class_declaration",
        "class",
        "abstract_class_declaration",
        "interface_declaration",
        "enum_declaration",
        "type_alias_declaration",
        "variable_declarator",
        "lexical_declaration",
        "variable_declaration",
        "public_field_definition",
        "export_statement",
    }
)

#: Language value -> node types that can back a :class:`ParsedSymbol`. Used to match
#: reported symbols onto tree nodes in :func:`compute_symbol_metrics`.
DEFINITION_NODE_TYPES: dict[str, frozenset[str]] = {
    "python": _PYTHON_DEFINITIONS,
    "javascript": _JS_DEFINITIONS,
    "jsx": _JS_DEFINITIONS,
    "typescript": _JS_DEFINITIONS,
    "tsx": _JS_DEFINITIONS,
}

#: Nodes that merely wrap a definition; metrics are computed on what they contain.
_WRAPPER_TYPES: frozenset[str] = frozenset(
    {
        "decorated_definition",
        "export_statement",
        "lexical_declaration",
        "variable_declaration",
        "variable_declarator",
        "public_field_definition",
        "expression_statement",
        "assignment",
        "pair",
    }
)

#: The callable/type nodes a wrapper is unwrapped to.
_UNWRAP_TARGETS: frozenset[str] = (
    _PYTHON_NESTED_FUNCTIONS | _JS_NESTED_FUNCTIONS | frozenset({"interface_declaration"})
)

#: Cognitive complexity: nodes that both increment and increase nesting.
_PYTHON_COGNITIVE_NEST_INC: frozenset[str] = frozenset(
    {
        "if_statement",
        "while_statement",
        "for_statement",
        "except_clause",
        "except_group_clause",
        "conditional_expression",
        "match_statement",
    }
)

_JS_COGNITIVE_NEST_INC: frozenset[str] = frozenset(
    {
        "if_statement",
        "while_statement",
        "do_statement",
        "for_statement",
        "for_in_statement",
        "for_of_statement",
        "catch_clause",
        "switch_statement",
        "ternary_expression",
        "conditional_expression",
    }
)

#: Cognitive complexity: nodes that increase nesting without an increment of their own.
_PYTHON_COGNITIVE_NEST_ONLY: frozenset[str] = frozenset({"function_definition", "lambda"})

_JS_COGNITIVE_NEST_ONLY: frozenset[str] = frozenset(
    {
        "function_declaration",
        "function_expression",
        "function",
        "arrow_function",
        "generator_function",
        "generator_function_declaration",
        "method_definition",
    }
)

_COGNITIVE_NEST_INC: dict[str, frozenset[str]] = {
    "python": _PYTHON_COGNITIVE_NEST_INC,
    "javascript": _JS_COGNITIVE_NEST_INC,
    "jsx": _JS_COGNITIVE_NEST_INC,
    "typescript": _JS_COGNITIVE_NEST_INC,
    "tsx": _JS_COGNITIVE_NEST_INC,
}

_COGNITIVE_NEST_ONLY: dict[str, frozenset[str]] = {
    "python": _PYTHON_COGNITIVE_NEST_ONLY,
    "javascript": _JS_COGNITIVE_NEST_ONLY,
    "jsx": _JS_COGNITIVE_NEST_ONLY,
    "typescript": _JS_COGNITIVE_NEST_ONLY,
    "tsx": _JS_COGNITIVE_NEST_ONLY,
}

#: Logical operators whose runs are counted as one cognitive increment per sequence.
_JS_LOGICAL_OPERATORS: frozenset[str] = frozenset({"&&", "||", "??"})

#: Call-expression node types, used for recursion detection.
_CALL_TYPES: dict[str, str] = {
    "python": "call",
    "javascript": "call_expression",
    "jsx": "call_expression",
    "typescript": "call_expression",
    "tsx": "call_expression",
}

#: String-ish nodes whose internals are irrelevant to the Halstead vocabulary.
_STRING_NODE_TYPES: dict[str, frozenset[str]] = {
    "python": frozenset({"string", "concatenated_string"}),
    "javascript": frozenset({"string", "template_string"}),
    "jsx": frozenset({"string", "template_string"}),
    "typescript": frozenset({"string", "template_string"}),
    "tsx": frozenset({"string", "template_string"}),
}

_PYTHON_OPERANDS: frozenset[str] = frozenset(
    {
        "identifier",
        "integer",
        "float",
        "string",
        "concatenated_string",
        "true",
        "false",
        "none",
        "ellipsis",
    }
)

_JS_OPERANDS: frozenset[str] = frozenset(
    {
        "identifier",
        "property_identifier",
        "private_property_identifier",
        "shorthand_property_identifier",
        "shorthand_property_identifier_pattern",
        "statement_identifier",
        "type_identifier",
        "predefined_type",
        "number",
        "string",
        "template_string",
        "regex",
        "true",
        "false",
        "null",
        "undefined",
        "this",
        "super",
    }
)

_OPERAND_NODE_TYPES: dict[str, frozenset[str]] = {
    "python": _PYTHON_OPERANDS,
    "javascript": _JS_OPERANDS,
    "jsx": _JS_OPERANDS,
    "typescript": _JS_OPERANDS,
    "tsx": _JS_OPERANDS,
}

#: Parameter names that carry no information for the caller.
_IMPLICIT_PARAMETERS: frozenset[str] = frozenset({"self", "cls", "mcs", "metacls"})

#: Upper bound (inclusive) of each cyclomatic-complexity grade -> letter.
#:
#: The bands follow the radon/Visual-Studio convention:
#: ``A`` 1-5 simple, ``B`` 6-10 well structured, ``C`` 11-20 slightly complex,
#: ``D`` 21-30 more than slightly complex, ``E`` 31-40 complex (alarming),
#: ``F`` 41+ error-prone, untestable.
COMPLEXITY_GRADE_BANDS: tuple[tuple[int, str], ...] = (
    (5, "A"),
    (10, "B"),
    (20, "C"),
    (30, "D"),
    (40, "E"),
)


# ---------------------------------------------------------------------------
# Small node helpers
# ---------------------------------------------------------------------------


def _type_of(node: Any) -> str:
    """Return ``node.type`` defensively (``""`` for ``None`` or exotic objects)."""
    return str(getattr(node, "type", "") or "")


def _operator_text(node: Any, source: bytes) -> str:
    """Return the textual operator of a binary/boolean node."""
    operator = field(node, "operator")
    if operator is not None:
        return node_text(operator, source).strip()
    left = field(node, "left")
    right = field(node, "right")
    if left is None or right is None:
        return ""
    try:
        return source[left.end_byte : right.start_byte].decode("utf-8", "replace").strip()
    except Exception:
        return ""


def _logical_operator(node: Any, language: str, source: bytes) -> str:
    """Return the logical operator of ``node``, or ``""`` when it is not a logical node."""
    node_type = _type_of(node)
    if language == "python":
        if node_type != "boolean_operator":
            return ""
        return _operator_text(node, source) or "and"
    if node_type != "binary_expression":
        return ""
    operator = _operator_text(node, source)
    return operator if operator in _JS_LOGICAL_OPERATORS else ""


def _is_decision(node: Any, language: str, decisions: frozenset[str], source: bytes) -> bool:
    """True when ``node`` contributes one decision point to cyclomatic complexity."""
    node_type = _type_of(node)
    if node_type not in decisions:
        return False
    if node_type == "binary_expression":
        return bool(_logical_operator(node, language, source))
    return True


def _definition_name(node: Any, source: bytes) -> str:
    """Return the declared name of a definition node, or ``""``."""
    name_node = field(node, "name")
    if name_node is None:
        return ""
    return node_text(name_node, source).strip()


def _callee_name(node: Any, source: bytes) -> str:
    """Return the simple callee identifier of a call node, or ``""``."""
    function_node = field(node, "function")
    if function_node is None:
        return ""
    text = node_text(function_node, source).strip()
    if not text:
        return ""
    # `self.method(...)` / `obj.method(...)` -> `method`; `pkg.fn(...)` -> `fn`.
    return text.rsplit(".", 1)[-1].strip()


def _unwrap_definition(node: Any, language: str) -> Any:
    """Descend through declaration wrappers to the function/class they contain.

    ``export const handler = async () => {}`` reaches the parser as an
    ``export_statement`` wrapping a ``lexical_declaration`` wrapping a
    ``variable_declarator`` wrapping the arrow function; complexity belongs to the arrow
    function. Returns ``node`` itself when no wrapped definition is found.
    """
    current = node
    for _ in range(6):
        if current is None or _type_of(current) not in _WRAPPER_TYPES:
            return current
        target = None
        for child in named_children(current):
            child_type = _type_of(child)
            if child_type in _UNWRAP_TARGETS:
                target = child
                break
            if child_type in _WRAPPER_TYPES:
                target = child
        if target is None:
            return current
        current = target
    return current


# ---------------------------------------------------------------------------
# Cyclomatic complexity
# ---------------------------------------------------------------------------


def cyclomatic_complexity(node: Any, language: str, *, source: bytes = b"") -> int:
    """Return McCabe's cyclomatic complexity of the code rooted at ``node``.

    The score is ``1 + decision_points``, where a decision point is any node listed in
    :data:`DECISION_NODE_TYPES` for the language — ``if``/``elif``, loops, ``except`` /
    ``catch``, ``case`` arms, ternaries, ``assert``, comprehension ``if`` clauses, and each
    ``and``/``or``/``&&``/``||``/``??`` operator. ``with`` blocks and ``else`` branches add
    nothing: an ``else`` introduces no new path beyond the ``if`` that owns it.

    Nested function, method and class definitions are **not** descended into — each is a
    symbol in its own right and is scored separately.

    Args:
        node: Any tree-sitter node; usually the definition node of a symbol.
        language: Analyzer language value.
        source: The bytes the tree was parsed from. Optional — it is only needed to read
            binary operators on bindings that do not expose ``node.text``.

    Returns:
        An integer ``>= 1``. Returns ``1`` for ``None`` or an unsupported language.
    """
    if node is None:
        return 1
    canonical = _normalise(language)
    decisions = DECISION_NODE_TYPES.get(canonical)
    if not decisions:
        return 1

    skip = NESTED_FUNCTION_TYPES.get(canonical, frozenset())
    count = 0
    try:
        for candidate in walk(node, skip_types=skip):
            if _is_decision(candidate, canonical, decisions, source):
                count += 1
    except Exception:  # pragma: no cover - defensive
        logger.exception("cyclomatic complexity walk failed for language %r", canonical)
        return max(1, count + 1)
    return count + 1


# ---------------------------------------------------------------------------
# Cognitive complexity (Sonar)
# ---------------------------------------------------------------------------


class _CognitiveState:
    """Mutable accumulator threaded through the cognitive-complexity traversal."""

    __slots__ = ("language", "nest_inc", "nest_only", "source", "self_name", "total", "truncated")

    def __init__(self, language: str, source: bytes, self_name: str) -> None:
        self.language = language
        self.source = source
        self.self_name = self_name
        self.nest_inc = _COGNITIVE_NEST_INC.get(language, frozenset())
        self.nest_only = _COGNITIVE_NEST_ONLY.get(language, frozenset())
        self.total = 0
        self.truncated = False


def _cognitive_children(node: Any, state: _CognitiveState, nesting: int, depth: int) -> None:
    """Visit every named child of ``node`` at the given nesting level."""
    for child in named_children(node):
        _cognitive_visit(child, state, nesting, depth + 1)


def _flatten_logical(
    node: Any,
    state: _CognitiveState,
    ops: list[str],
    operands: list[Any],
) -> None:
    """Collect the in-order operator run and the non-logical operands of a chain."""
    operator = _logical_operator(node, state.language, state.source)
    if not operator:
        operands.append(node)
        return
    left = field(node, "left")
    right = field(node, "right")
    if left is None or right is None:
        operands.extend(named_children(node))
        ops.append(operator)
        return
    _flatten_logical(left, state, ops, operands)
    ops.append(operator)
    _flatten_logical(right, state, ops, operands)


def _cognitive_logical(node: Any, state: _CognitiveState, nesting: int, depth: int) -> None:
    """Score one logical-operator chain: +1 per run of the same operator."""
    ops: list[str] = []
    operands: list[Any] = []
    _flatten_logical(node, state, ops, operands)
    previous = ""
    for operator in ops:
        if operator != previous:
            state.total += 1
        previous = operator
    for operand in operands:
        _cognitive_visit(operand, state, nesting, depth + 1)


def _cognitive_if(node: Any, state: _CognitiveState, nesting: int, depth: int) -> None:
    """Score an ``if`` chain: the ``if`` nests, every ``elif``/``else`` is a flat +1."""
    state.total += 1 + nesting
    _cognitive_visit(field(node, "condition"), state, nesting, depth + 1)
    _cognitive_visit(field(node, "consequence"), state, nesting + 1, depth + 1)

    # Python: `elif` arrives as repeated `elif_clause` children of the `if_statement`.
    for clause in children_of_type(node, "elif_clause"):
        state.total += 1
        _cognitive_visit(field(clause, "condition"), state, nesting, depth + 1)
        _cognitive_visit(field(clause, "consequence"), state, nesting + 1, depth + 1)

    alternative = field(node, "alternative") or first_child_of_type(node, "else_clause")
    guard = 0
    while alternative is not None and guard < 64:
        guard += 1
        branch = alternative
        if _type_of(branch) == "else_clause":
            body = field(branch, "body")
            children = [body] if body is not None else named_children(branch)
        else:
            children = [branch]
        inner = children[0] if len(children) == 1 else None
        if inner is not None and _type_of(inner) == "if_statement":
            # `else if` / `elif`: +1 without a nesting penalty, then keep unrolling.
            state.total += 1
            _cognitive_visit(field(inner, "condition"), state, nesting, depth + 1)
            _cognitive_visit(field(inner, "consequence"), state, nesting + 1, depth + 1)
            alternative = field(inner, "alternative") or first_child_of_type(inner, "else_clause")
            continue
        state.total += 1
        for child in children:
            _cognitive_visit(child, state, nesting + 1, depth + 1)
        alternative = None


def _is_labelled_jump(node: Any) -> bool:
    """True for ``break outer;`` / ``continue outer;`` (a jump to a label)."""
    if _type_of(node) not in ("break_statement", "continue_statement"):
        return False
    return any(_type_of(child) == "statement_identifier" for child in named_children(node))


def _cognitive_visit(node: Any, state: _CognitiveState, nesting: int, depth: int) -> None:
    """Score one node and recurse into its children."""
    if node is None:
        return
    if depth > _MAX_AST_DEPTH:
        state.truncated = True
        return

    node_type = _type_of(node)

    if node_type == "if_statement":
        _cognitive_if(node, state, nesting, depth)
        return

    if _logical_operator(node, state.language, state.source):
        _cognitive_logical(node, state, nesting, depth)
        return

    if node_type in state.nest_inc:
        state.total += 1 + nesting
        _cognitive_children(node, state, nesting + 1, depth)
        return

    if node_type in state.nest_only:
        _cognitive_children(node, state, nesting + 1, depth)
        return

    if _is_labelled_jump(node):
        state.total += 1
        return

    if (
        state.self_name
        and node_type == _CALL_TYPES.get(state.language, "")
        and _callee_name(node, state.source) == state.self_name
    ):
        state.total += 1

    _cognitive_children(node, state, nesting, depth)


def cognitive_complexity(node: Any, language: str, *, source: bytes = b"") -> int:
    """Return the Sonar cognitive complexity of the code rooted at ``node``.

    The implementation follows *Cognitive Complexity, a new way of measuring
    understandability* (SonarSource):

    * **+1** for every break in linear flow: ``if``, ternary, every loop, ``except`` /
      ``catch``, ``switch`` / ``match`` (once, not per arm) and labelled ``break`` /
      ``continue``.
    * **+nesting** on top of that increment for structures inside other structures. The
      analysed symbol itself is level 0, so its own body is never penalised.
    * ``else`` and ``else if`` / ``elif`` cost a flat **+1** with no nesting penalty, so a
      long ``if``/``elif``/``else`` ladder stays cheap while a nested one gets expensive.
    * **+1 per sequence** of like binary logical operators: ``a && b && c`` is 1,
      ``a && b || c`` is 2, ``a && (b || c)`` is 2.
    * **+1 for recursion** — every call to the symbol's own name.
    * Nested functions and lambdas add nesting but no increment of their own.

    Documented deviations from the specification:

    1. Recursion is only detected when ``node`` is itself a named definition (the name is
       read from the node); mutual recursion between two symbols is not detected.
    2. ``try`` and ``finally`` cost nothing (only ``except``/``catch`` increments), which
       matches Sonar; a ``for``/``while``/``try`` ``else`` clause in Python is treated as
       plain nesting rather than as an ``else`` increment.
    3. Traversal stops at :data:`_MAX_AST_DEPTH` levels to stay safe on machine-generated
       files; the (already very large) score is returned truncated.
    4. Unary ``not`` / ``!`` is not counted.

    Args:
        node: Subtree root — normally the symbol's definition node.
        language: Analyzer language value.
        source: Bytes the tree came from; only needed when the bindings do not expose
            ``node.text``.

    Returns:
        A non-negative integer (``0`` for straight-line code, ``None`` nodes and
        unsupported languages).
    """
    if node is None:
        return 0
    canonical = _normalise(language)
    if canonical not in _COGNITIVE_NEST_INC:
        return 0

    state = _CognitiveState(canonical, source, _definition_name(node, source))
    try:
        node_type = _type_of(node)
        if node_type in state.nest_only or node_type in NESTED_FUNCTION_TYPES.get(
            canonical, frozenset()
        ):
            # The analysed symbol is the baseline: its body starts at nesting level 0.
            _cognitive_children(node, state, 0, 0)
        else:
            _cognitive_visit(node, state, 0, 0)
    except RecursionError:  # pragma: no cover - guarded by _MAX_AST_DEPTH
        logger.warning("cognitive complexity hit the recursion limit; score truncated")
    except Exception:  # pragma: no cover - defensive
        logger.exception("cognitive complexity failed for language %r", canonical)
    if state.truncated:
        logger.debug("cognitive complexity truncated at depth %d", _MAX_AST_DEPTH)
    return max(0, state.total)


# ---------------------------------------------------------------------------
# Nesting depth
# ---------------------------------------------------------------------------


def max_nesting_depth(node: Any, language: str) -> int:
    """Return the deepest level of nested control flow inside ``node``.

    Counted constructs are listed in :data:`NESTING_NODE_TYPES`: ``if``, loops, ``try`` /
    ``with`` / ``switch`` / ``match``. ``elif``/``else`` clauses are not counted separately
    (an ``if``/``elif``/``else`` ladder is depth 1), an ``else if`` written as a nested
    ``if_statement`` inside an ``else_clause`` is likewise flattened, and nested function
    definitions are not descended into.

    Args:
        node: Subtree root — normally the symbol's definition node.
        language: Analyzer language value.

    Returns:
        ``0`` for straight-line code, ``1`` for a single ``if``, and so on.
    """
    if node is None:
        return 0
    canonical = _normalise(language)
    nesting_types = NESTING_NODE_TYPES.get(canonical)
    if not nesting_types:
        return 0

    skip = NESTED_FUNCTION_TYPES.get(canonical, frozenset())
    best = 0
    stack: list[tuple[Any, int]] = [(node, 0)]
    while stack:
        current, depth = stack.pop()
        level = depth
        current_type = _type_of(current)
        if current_type in nesting_types and not _is_else_if(current, current_type):
            level = depth + 1
            if level > best:
                best = level
        if current is not node and current_type in skip:
            continue
        for child in named_children(current):
            stack.append((child, level))
    return best


def _is_else_if(node: Any, node_type: str) -> bool:
    """True when ``node`` is the ``if`` of an ``else if`` chain (no extra nesting)."""
    if node_type != "if_statement":
        return False
    parent = getattr(node, "parent", None)
    return _type_of(parent) == "else_clause"


# ---------------------------------------------------------------------------
# Parameters, Halstead volume and the maintainability index
# ---------------------------------------------------------------------------


def _parameter_name(raw: str) -> str:
    """Extract the bare parameter name from a rendered parameter string."""
    text = str(raw or "").strip()
    if not text:
        return ""
    for separator in (":", "="):
        position = text.find(separator)
        if position >= 0:
            text = text[:position]
    text = text.strip().lstrip("*").lstrip(".").strip()
    if text in ("", "*", "/"):
        return ""
    return text


def count_parameters(symbol: ParsedSymbol) -> int:
    """Return the number of caller-supplied parameters of ``symbol``.

    The implicit receiver of a Python method (``self`` / ``cls`` / ``mcs``) is excluded,
    as are the bare ``*`` and ``/`` markers that only separate keyword-only and
    positional-only groups. A destructured JavaScript parameter (``{ a, b }``) counts as
    one parameter, which is what it is at the call site.

    Args:
        symbol: The parsed symbol whose :attr:`ParsedSymbol.parameters` were filled in by
            the language parser.

    Returns:
        A non-negative count; ``0`` for classes, variables and ``None``.
    """
    if symbol is None:
        return 0
    parameters = getattr(symbol, "parameters", None) or []
    language = _normalise(getattr(symbol, "language", ""))
    symbol_type = str(getattr(symbol, "symbol_type", "") or "")
    is_bound = symbol_type in ("method", "property") or bool(
        getattr(symbol, "parent_qualified_name", None)
    )

    count = 0
    for index, raw in enumerate(parameters):
        name = _parameter_name(str(raw))
        if not name:
            continue
        if index == 0 and language == "python" and is_bound and name in _IMPLICIT_PARAMETERS:
            continue
        count += 1
    return count


def halstead_volume(node: Any, source: bytes, language: str) -> float:
    """Return an approximation of Halstead's volume ``V = N * log2(n)``.

    Operators are the anonymous (unnamed) tokens of the syntax tree — keywords,
    punctuation and operator symbols — and operands are the identifier and literal nodes
    listed per language. This is an approximation of the classic definition: tree-sitter's
    tokenisation, not Halstead's original table, decides what a token is. It is stable,
    monotonic in program size and adequate for the maintainability index, which is the
    only consumer.

    String literals are treated as single operands (their quotes and interpolation
    fragments are not tokenised), and nested function definitions are excluded, exactly as
    in :func:`cyclomatic_complexity`.

    Args:
        node: Subtree root.
        source: The bytes the tree was parsed from — required to read operand text.
        language: Analyzer language value.

    Returns:
        ``0.0`` for an empty or single-token subtree, otherwise a positive volume.
    """
    if node is None:
        return 0.0
    canonical = _normalise(language)
    operand_types = _OPERAND_NODE_TYPES.get(canonical)
    if not operand_types:
        return 0.0

    skip = NESTED_FUNCTION_TYPES.get(canonical, frozenset()) | _STRING_NODE_TYPES.get(
        canonical, frozenset()
    )
    operators: dict[str, int] = {}
    operands: dict[str, int] = {}
    try:
        for candidate in walk(node, skip_types=skip):
            if not getattr(candidate, "is_named", True):
                token = _type_of(candidate).strip()
                if token:
                    operators[token] = operators.get(token, 0) + 1
                continue
            if _type_of(candidate) in operand_types:
                text = node_text(candidate, source).strip()
                if text:
                    operands[text] = operands.get(text, 0) + 1
    except Exception:  # pragma: no cover - defensive
        logger.exception("halstead volume walk failed for language %r", canonical)
        return 0.0

    vocabulary = len(operators) + len(operands)
    length_ = sum(operators.values()) + sum(operands.values())
    if vocabulary <= 1 or length_ <= 0:
        return 0.0
    return float(length_) * math.log2(vocabulary)


def maintainability_index(
    volume: float,
    cyclomatic: int,
    loc: int,
    comment_ratio: float,
) -> float:
    """Return the SEI maintainability index, normalised to ``0..100``.

    The formula is the standard comment-aware SEI variant used by Visual Studio and
    radon::

        raw = 171
              - 5.2  * ln(halstead_volume)
              - 0.23 * cyclomatic_complexity
              - 16.2 * ln(lines_of_code)
              + 50   * sin(sqrt(2.4 * comment_ratio))

        MI  = clamp(raw * 100 / 171, 0, 100)

    ``ln`` inputs are floored at 1 so an empty or single-token symbol cannot produce a
    domain error, and ``comment_ratio`` is clamped to ``0..1`` (the sine term contributes
    at most ``+50`` raw points, i.e. about 29 normalised points, for a heavily documented
    unit).

    Interpretation of the normalised value: ``>= 85`` highly maintainable, ``65..84``
    moderately maintainable, ``< 65`` difficult to maintain.

    Args:
        volume: Halstead volume from :func:`halstead_volume`.
        cyclomatic: Cyclomatic complexity of the same unit.
        loc: Lines of code (source lines, excluding blanks and comments).
        comment_ratio: Documentation density in ``0..1``, from
            :func:`codelens_analyzer.metrics.loc.comment_ratio`.

    Returns:
        A float in ``0.0..100.0`` rounded to two decimals; higher is better.
    """
    try:
        safe_volume = max(float(volume), 1.0)
        safe_loc = max(int(loc), 1)
        safe_cyclomatic = max(float(cyclomatic), 0.0)
        ratio = min(1.0, max(0.0, float(comment_ratio)))
    except (TypeError, ValueError):
        logger.debug("maintainability_index received non-numeric inputs; returning 100.0")
        return 100.0

    raw = (
        171.0
        - 5.2 * math.log(safe_volume)
        - 0.23 * safe_cyclomatic
        - 16.2 * math.log(safe_loc)
        + 50.0 * math.sin(math.sqrt(2.4 * ratio))
    )
    return round(min(100.0, max(0.0, raw * 100.0 / 171.0)), 2)


def complexity_grade(score: int) -> str:
    """Map a cyclomatic complexity score onto a letter grade.

    Bands (:data:`COMPLEXITY_GRADE_BANDS`, the radon / Visual Studio convention):

    ======  ==========  ==================================================
    Grade   Score       Meaning
    ======  ==========  ==================================================
    A       1 - 5       simple, low risk
    B       6 - 10      well structured, stable
    C       11 - 20     slightly complex, moderate risk
    D       21 - 30     more than slightly complex, high risk
    E       31 - 40     complex, alarming — refactor
    F       41+         error-prone, effectively untestable
    ======  ==========  ==================================================

    Args:
        score: A cyclomatic complexity value (values below 1 are treated as 1).

    Returns:
        One of ``"A"``..``"F"``.
    """
    try:
        value = int(score)
    except (TypeError, ValueError):
        return "A"
    for upper, grade in COMPLEXITY_GRADE_BANDS:
        if value <= upper:
            return grade
    return "F"


# ---------------------------------------------------------------------------
# Whole-file computation
# ---------------------------------------------------------------------------


def _definition_index(
    root: Any,
    language: str,
) -> tuple[dict[int, Any], list[tuple[int, int, Any]]]:
    """Index every definition node of a tree by start byte and by line span."""
    by_start: dict[int, Any] = {}
    spans: list[tuple[int, int, Any]] = []
    definition_types = DEFINITION_NODE_TYPES.get(language, frozenset())
    if not definition_types or root is None:
        return by_start, spans

    for node in walk(root):
        if _type_of(node) not in definition_types:
            continue
        start_byte = int(getattr(node, "start_byte", 0) or 0)
        by_start.setdefault(start_byte, node)
        span = node_span(node)
        spans.append((span.start_line, span.end_line, node))
    return by_start, spans


def _match_symbol_node(
    symbol: ParsedSymbol,
    by_start: dict[int, Any],
    spans: list[tuple[int, int, Any]],
) -> Any | None:
    """Find the tree node backing ``symbol``: exact start byte first, then line span."""
    span = symbol.span
    node = by_start.get(int(span.start_byte))
    if node is not None:
        return node

    best: Any | None = None
    best_size: int | None = None
    for start_line, end_line, candidate in spans:
        if start_line <= span.start_line and end_line >= span.end_line:
            size = end_line - start_line
            if best_size is None or size < best_size:
                best, best_size = candidate, size
    if best is not None:
        return best

    for start_line, _end_line, candidate in spans:
        if start_line == span.start_line:
            return candidate
    return None


def compute_symbol_metrics(output: ParseOutput) -> dict[str, SymbolMetrics]:
    """Compute :class:`SymbolMetrics` for every symbol of one parsed file.

    Symbols are matched onto syntax nodes by ``start_byte`` and, when that fails (a
    decorated Python function whose span starts at the decorator, an exported JavaScript
    binding, a parser that reports the name node), by choosing the smallest definition node
    whose line span contains the symbol. A matched wrapper — ``export``, ``const`` or a
    decorator — is unwrapped to the function or class it declares.

    ``fan_in``, ``fan_out`` and ``instability`` are deliberately left at ``0``: they are
    properties of the dependency graph, not of a single file, and are filled in by
    :mod:`codelens_analyzer.metrics.coupling` once the graph exists.

    Args:
        output: A :class:`~codelens_analyzer.parsers.base.ParseOutput` from
            ``LanguageParser.parse_detailed``.

    Returns:
        A mapping of **graph node id** (``"{file_path}::{qualified_name}"``, see
        :func:`codelens_analyzer.models.node_id`) to its metrics — the same keying as
        :attr:`RepositoryAnalysis.metrics`, so per-file results merge without re-keying.
        Returns ``{}`` when the file has no tree (missing grammar, oversized file, parse
        failure); it never raises.
    """
    if output is None:
        return {}
    tree = getattr(output, "tree", None)
    parsed = getattr(output, "file", None)
    if tree is None or parsed is None:
        return {}
    root = getattr(tree, "root_node", None)
    if root is None:
        return {}

    language = _normalise(getattr(output, "language", "") or parsed.language)
    source: bytes = getattr(output, "source", b"") or b""
    try:
        text = source.decode("utf-8", "replace")
    except Exception:  # pragma: no cover - decode with errors="replace" cannot raise
        text = ""

    try:
        by_start, spans = _definition_index(root, language)
    except Exception:  # pragma: no cover - defensive
        logger.exception("could not index definitions of %s", parsed.path)
        by_start, spans = {}, []

    results: dict[str, SymbolMetrics] = {}
    for symbol in parsed.symbols:
        try:
            metrics = _metrics_for_symbol(
                symbol, parsed.path, language, text, source, by_start, spans
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception(
                "metrics failed for %s in %s; skipping symbol", symbol.qualified_name, parsed.path
            )
            continue
        key = node_id(parsed.path, symbol.qualified_name)
        existing = results.get(key)
        if existing is not None and existing.cyclomatic_complexity >= metrics.cyclomatic_complexity:
            # Overloads / re-declarations share a qualified name; keep the worst offender.
            continue
        results[key] = metrics
    return results


def _metrics_for_symbol(
    symbol: ParsedSymbol,
    path: str,
    language: str,
    text: str,
    source: bytes,
    by_start: dict[int, Any],
    spans: list[tuple[int, int, Any]],
) -> SymbolMetrics:
    """Build the metrics of a single symbol (helper for :func:`compute_symbol_metrics`)."""
    counts = loc_for_span(text, symbol.span.start_line, symbol.span.end_line, language=language)
    node = _match_symbol_node(symbol, by_start, spans)
    if node is not None:
        node = _unwrap_definition(node, language)

    if node is None:
        logger.debug("no syntax node matched symbol %s in %s", symbol.qualified_name, path)
        cyclomatic = 1
        cognitive = 0
        nesting = 0
        volume = 0.0
    else:
        cyclomatic = cyclomatic_complexity(node, language, source=source)
        cognitive = cognitive_complexity(node, language, source=source)
        nesting = max_nesting_depth(node, language)
        volume = halstead_volume(node, source, language)

    return SymbolMetrics(
        qualified_name=symbol.qualified_name,
        file_path=path,
        cyclomatic_complexity=cyclomatic,
        cognitive_complexity=cognitive,
        loc=counts.code,
        parameter_count=count_parameters(symbol),
        max_nesting_depth=nesting,
        fan_in=0,
        fan_out=0,
        instability=0.0,
        maintainability_index=maintainability_index(
            volume, cyclomatic, counts.code, loc_comment_ratio(counts)
        ),
    )
