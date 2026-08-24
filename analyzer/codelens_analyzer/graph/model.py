from __future__ import annotations

# ===========================================================================
# EDGE DIRECTION CONVENTION — NORMATIVE FOR THE WHOLE PRODUCT
# ===========================================================================
#
# An edge always points **from the dependent to the dependency**:
#
#     caller    -> callee            (calls)
#     importer  -> imported          (imports)
#     subclass  -> superclass        (extends / implements)
#     file      -> symbol declared   (defines)
#     endpoint  -> handler           (exposes)
#     test      -> code under test   (tests)
#     user      -> named reference   (uses)
#
# Read it as "A -> B" == "A needs B". Two consequences that every downstream module,
# the REST API and the frontend rely on:
#
#     "Who is affected if I change X?"  ->  graph.predecessors(X)   (REVERSE traversal)
#                                           traversal.bfs_dependents(...)
#     "What does X rely on?"            ->  graph.successors(X)     (FORWARD traversal)
#                                           traversal.bfs_dependencies(...)
#
# Blast radius, impact analysis and the `symbols_affected` / `apis_affected` /
# `tests_affected` counters are therefore all computed by walking edges *backwards*.
# Inverting an edge silently inverts the product's core answer, so never "fix" a
# direction locally — change the builder and this comment together.
#
# ---------------------------------------------------------------------------
# Storage model
# ---------------------------------------------------------------------------
#
# `DependencyGraph` wraps a `networkx.MultiDiGraph`. The multigraph key is the edge
# **type**, which makes (source, target, type) the natural primary key of an edge: adding
# the same relationship twice merges instead of duplicating (max confidence, first line,
# an `occurrences` counter in `attrs`). Node ids come from
# `codelens_analyzer.models.node_id` / `file_node_id`, plus `external_node_id` here for
# targets that live outside the repository.
#
# networkx is a declared dependency of this package, but importing it is still guarded:
# when it is missing the graph falls back to a small internal multi-digraph so that
# parsing, building and traversal keep working (only the networkx-backed centrality and
# cycle algorithms degrade — see `metrics.py` and `cycle_detection.py`).
import logging
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from ..models import FILE_NODE_PREFIX, NODE_ID_SEPARATOR, file_node_id, node_id

logger = logging.getLogger(__name__)

__all__ = [
    "EDGE_TYPES",
    "EXTERNAL_NODE_PREFIX",
    "HAS_NETWORKX",
    "KIND_EXTERNAL",
    "KIND_FILE",
    "KIND_SYMBOL",
    "NODE_KINDS",
    "DependencyGraph",
    "GraphEdge",
    "GraphNode",
    "adjacency",
    "external_node_id",
    "make_edge_id",
    "to_networkx_digraph",
]

try:  # pragma: no cover - exercised implicitly by the import itself
    import networkx as nx

    HAS_NETWORKX = True
except Exception as _exc:  # pragma: no cover - only on a broken install
    nx = None  # type: ignore[assignment]
    HAS_NETWORKX = False
    logger.warning(
        "networkx is unavailable (%s: %s); the dependency graph falls back to its "
        "built-in adjacency store and centrality/cycle algorithms degrade",
        type(_exc).__name__,
        _exc,
    )

#: Node kind for a declaration parsed out of a repository file.
KIND_SYMBOL = "symbol"

#: Node kind for a whole source file.
KIND_FILE = "file"

#: Node kind for a target outside the repository (third-party module, unresolved callee).
KIND_EXTERNAL = "external"

#: Every valid :attr:`GraphNode.kind`.
NODE_KINDS: frozenset[str] = frozenset({KIND_SYMBOL, KIND_FILE, KIND_EXTERNAL})

#: Prefix of an external node id (``"external::requests"``).
EXTERNAL_NODE_PREFIX = "external::"

#: Every valid :attr:`GraphEdge.type` — the values of ``app.models.enums.RelationshipType``.
EDGE_TYPES: frozenset[str] = frozenset(
    {"imports", "calls", "extends", "implements", "defines", "exposes", "uses", "tests"}
)

#: Separator inside a generated edge id; ``|`` cannot occur in a path or a symbol name.
_EDGE_ID_SEPARATOR = "|"


# ---------------------------------------------------------------------------
# Coercion helpers (database rows and JSON payloads are untrusted input)
# ---------------------------------------------------------------------------


def _as_str(value: Any, default: str = "") -> str:
    """Coerce ``value`` to ``str``, rendering ``str``-mixin enums as their value.

    ``str(Language.PYTHON)`` yields ``"Language.PYTHON"`` on Python 3.11, which would
    poison node payloads; ``str.__str__`` returns the underlying ``"python"`` instead.
    """
    if value is None:
        return default
    if isinstance(value, str):
        return str.__str__(value)
    inner = getattr(value, "value", None)
    if isinstance(inner, str):
        return inner
    return str(value)


def _as_int(value: Any, default: int = 0) -> int:
    """Coerce ``value`` to ``int``, returning ``default`` for junk input."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    """Coerce ``value`` to ``float``, returning ``default`` for junk input."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: Any, default: bool) -> bool:
    """Coerce ``value`` to ``bool``, understanding the usual JSON/SQL spellings."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "t", "yes", "y", "1"):
            return True
        if lowered in ("false", "f", "no", "n", "0", ""):
            return False
        return default
    try:
        return bool(value)
    except Exception:  # pragma: no cover - exotic objects
        return default


def _as_attrs(value: Any) -> dict[str, Any]:
    """Return a shallow copy of an attribute mapping, tolerating ``None`` and junk."""
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    return {}


def _normalize_types(types: Iterable[str] | str | None) -> frozenset[str] | None:
    """Normalise an edge-type filter to a frozenset, or ``None`` for 'all types'."""
    if types is None:
        return None
    if isinstance(types, str):
        return frozenset({types.strip().lower()})
    normalized = frozenset(_as_str(item).strip().lower() for item in types if _as_str(item).strip())
    return normalized or None


# ---------------------------------------------------------------------------
# Identity helpers
# ---------------------------------------------------------------------------


def external_node_id(name: str) -> str:
    """Return the node id for a dependency that lives outside the repository.

    Args:
        name: A module specifier (``"requests"``, ``"@nestjs/common"``) or a callee
            expression (``"boto3.client"``) exactly as it appeared in the source.

    Returns:
        ``"external::{name}"``. Unresolved edges point here instead of being dropped, so
        third-party coupling stays visible and the backend can persist ``target_name``.
    """
    return f"{EXTERNAL_NODE_PREFIX}{_as_str(name).strip()}"


def make_edge_id(source: str, target: str, edge_type: str) -> str:
    """Return the deterministic id of the ``(source, target, type)`` relationship."""
    return f"{source}{_EDGE_ID_SEPARATOR}{edge_type}{_EDGE_ID_SEPARATOR}{target}"


def _infer_kind(identifier: str) -> str:
    """Infer a node kind from the shape of a node id."""
    if identifier.startswith(EXTERNAL_NODE_PREFIX):
        return KIND_EXTERNAL
    if identifier.startswith(FILE_NODE_PREFIX):
        return KIND_FILE
    return KIND_SYMBOL


def _short_name(qualified_name: str) -> str:
    """Return the last dotted/slashed component of a qualified name."""
    tail = qualified_name.rsplit("/", 1)[-1]
    return tail.rsplit(".", 1)[-1] or qualified_name


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class GraphNode:
    """A vertex of the dependency graph: a symbol, a file, or an external target.

    Attributes:
        id: Canonical node id — ``"{file_path}::{qualified_name}"`` for symbols,
            ``"file::{path}"`` for files, ``"external::{name}"`` for external targets.
        kind: One of :data:`NODE_KINDS`.
        name: Short display name (``"calculate"``, ``"draft.py"``, ``"requests"``).
        qualified_name: Dotted/slashed name unique inside its file.
        file_path: Repository-relative POSIX path; empty for external nodes.
        symbol_type: ``app.models.enums.SymbolType`` value (``"function"``, ``"class"``,
            ``"api_endpoint"``, ``"module"`` for file nodes ...).
        language: ``app.models.enums.Language`` value.
        is_test: True when the symbol or file is automated test code.
        is_exported: True when the symbol is part of its module's public surface.
        loc: Lines of code covered by the node.
        complexity: Cyclomatic complexity when known (1 for an unmeasured symbol).
        line: 1-based start line of the declaration.
        attrs: Free-form extras (``end_line``, ``fan_in``, ``depth``, ``is_impacted`` ...)
            that travel with the node into the API payload and the JSONB impact graph.
    """

    id: str
    kind: str = KIND_SYMBOL
    name: str = ""
    qualified_name: str = ""
    file_path: str = ""
    symbol_type: str = ""
    language: str = "unknown"
    is_test: bool = False
    is_exported: bool = True
    loc: int = 0
    complexity: int = 1
    line: int = 0
    attrs: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalise the kind and backfill ``name`` / ``qualified_name`` from the id."""
        self.id = _as_str(self.id)
        self.kind = _as_str(self.kind, KIND_SYMBOL) or KIND_SYMBOL
        if self.kind not in NODE_KINDS:
            logger.debug("unknown node kind %r on %s; treating it as a symbol", self.kind, self.id)
            self.kind = KIND_SYMBOL
        if not self.qualified_name:
            if self.kind == KIND_FILE:
                self.qualified_name = self.file_path or self.id[len(FILE_NODE_PREFIX) :]
            elif self.kind == KIND_EXTERNAL:
                self.qualified_name = self.id[len(EXTERNAL_NODE_PREFIX) :]
            elif NODE_ID_SEPARATOR in self.id:
                self.qualified_name = self.id.split(NODE_ID_SEPARATOR, 1)[1]
        if not self.name:
            self.name = _short_name(self.qualified_name) if self.qualified_name else self.id
        if not self.file_path and self.kind == KIND_SYMBOL and NODE_ID_SEPARATOR in self.id:
            self.file_path = self.id.split(NODE_ID_SEPARATOR, 1)[0]

    @property
    def is_external(self) -> bool:
        """True when the node refers to something outside the repository."""
        return self.kind == KIND_EXTERNAL

    @property
    def label(self) -> str:
        """Human-facing label used by the API (``GraphNodeRead.label``)."""
        return self.name or self.qualified_name or self.id

    @property
    def start_line(self) -> int:
        """Alias of :attr:`line`, matching the ``symbols.start_line`` column."""
        return self.line

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation of this node."""
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "qualified_name": self.qualified_name,
            "file_path": self.file_path,
            "symbol_type": self.symbol_type,
            "language": self.language,
            "is_test": self.is_test,
            "is_exported": self.is_exported,
            "loc": self.loc,
            "complexity": self.complexity,
            "line": self.line,
            "attrs": dict(self.attrs),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GraphNode:
        """Build a node from a JSON payload **or** a database row.

        Accepts the aliases the backend uses (``path``/``file``, ``type``,
        ``start_line``, ``label``, ``node_id``) and rebuilds the id from
        ``file_path`` + ``qualified_name`` when it is absent, so
        :func:`codelens_analyzer.graph.builder.build_graph_from_records` can feed
        ``symbols`` / ``files`` rows straight in.
        """
        file_path = _as_str(data.get("file_path") or data.get("path") or data.get("file"))
        qualified_name = _as_str(data.get("qualified_name") or data.get("qname"))
        identifier = _as_str(data.get("id") or data.get("node_id"))
        kind = _as_str(data.get("kind"))
        if not identifier:
            if kind == KIND_FILE and file_path:
                identifier = file_node_id(file_path)
            elif kind == KIND_EXTERNAL and qualified_name:
                identifier = external_node_id(qualified_name)
            elif file_path and qualified_name:
                identifier = node_id(file_path, qualified_name)
            elif file_path:
                identifier = file_node_id(file_path)
            else:
                identifier = qualified_name
        return cls(
            id=identifier,
            kind=kind or _infer_kind(identifier),
            name=_as_str(data.get("name") or data.get("label")),
            qualified_name=qualified_name,
            file_path=file_path,
            symbol_type=_as_str(data.get("symbol_type") or data.get("type")),
            language=_as_str(data.get("language"), "unknown") or "unknown",
            is_test=_as_bool(data.get("is_test"), False),
            is_exported=_as_bool(data.get("is_exported"), True),
            loc=_as_int(data.get("loc")),
            complexity=_as_int(data.get("complexity"), 1),
            line=_as_int(data.get("line", data.get("start_line", 0))),
            attrs=_as_attrs(data.get("attrs")),
        )


# ---------------------------------------------------------------------------
# Edges
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class GraphEdge:
    """A directed relationship pointing from a dependent to its dependency.

    Attributes:
        id: Deterministic ``"{source}|{type}|{target}"`` id, filled in automatically.
        source: Node id of the dependent (the caller / importer / subclass).
        target: Node id of the dependency; an ``external::`` id when unresolved.
        type: One of :data:`EDGE_TYPES`.
        confidence: ``0.0..1.0`` — how sure the resolver is about ``target``.
        line: 1-based line of the reference in the *source* file, when known.
        resolved: True when ``target`` is a real repository node. False means ``target``
            is an ``external::`` placeholder and ``attrs["target_name"]`` holds the raw
            text — the backend persists that in ``relationships.target_name``.
        attrs: Extras such as ``target_name``, ``target_module``, ``strategy`` (how the
            target was found) and ``occurrences`` (how many identical references merged).
    """

    id: str = ""
    source: str = ""
    target: str = ""
    type: str = "uses"
    confidence: float = 1.0
    line: int | None = None
    resolved: bool = True
    attrs: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalise the type, clamp the confidence and derive a missing id."""
        self.source = _as_str(self.source)
        self.target = _as_str(self.target)
        self.type = (_as_str(self.type, "uses") or "uses").strip().lower()
        if self.type not in EDGE_TYPES:
            logger.debug("unknown edge type %r (%s -> %s)", self.type, self.source, self.target)
        self.confidence = min(1.0, max(0.0, _as_float(self.confidence, 1.0)))
        if self.line is not None:
            self.line = _as_int(self.line)
        if not self.id:
            self.id = make_edge_id(self.source, self.target, self.type)

    @property
    def key(self) -> tuple[str, str, str]:
        """The ``(source, target, type)`` identity used for de-duplication."""
        return (self.source, self.target, self.type)

    @property
    def target_name(self) -> str:
        """Raw textual target recorded for unresolved edges (``""`` when resolved)."""
        return _as_str(self.attrs.get("target_name"))

    @property
    def occurrences(self) -> int:
        """How many identical references were merged into this edge (at least 1)."""
        return max(1, _as_int(self.attrs.get("occurrences"), 1))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation of this edge."""
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "type": self.type,
            "confidence": self.confidence,
            "line": self.line,
            "resolved": self.resolved,
            "attrs": dict(self.attrs),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GraphEdge:
        """Build an edge from a JSON payload **or** a ``relationships`` row.

        Accepts ``source_id``/``target_id``/``*_node_id`` aliases and, when the target is
        missing but ``target_name`` / ``target_module`` is present, points the edge at the
        matching ``external::`` node with ``resolved=False``.
        """
        source = _as_str(
            data.get("source") or data.get("source_id") or data.get("source_node_id")
        )
        target = _as_str(
            data.get("target") or data.get("target_id") or data.get("target_node_id")
        )
        attrs = _as_attrs(data.get("attrs"))
        target_name = _as_str(data.get("target_name") or attrs.get("target_name"))
        target_module = _as_str(data.get("target_module") or attrs.get("target_module"))
        if not target and (target_name or target_module):
            target = external_node_id(target_name or target_module)
        if target_name:
            attrs.setdefault("target_name", target_name)
        if target_module:
            attrs.setdefault("target_module", target_module)
        edge_type = _as_str(
            data.get("type") or data.get("edge_type") or data.get("relationship_type"), "uses"
        )
        raw_line = data.get("line")
        default_resolved = bool(target) and not target.startswith(EXTERNAL_NODE_PREFIX)
        return cls(
            id=_as_str(data.get("id")),
            source=source,
            target=target,
            type=edge_type,
            confidence=_as_float(data.get("confidence"), 1.0),
            line=None if raw_line is None else _as_int(raw_line),
            resolved=_as_bool(data.get("resolved"), default_resolved),
            attrs=attrs,
        )


def _merge_nodes(existing: GraphNode, incoming: GraphNode) -> GraphNode:
    """Merge two nodes with the same id, promoting placeholders to real declarations."""
    if existing.kind == KIND_EXTERNAL and incoming.kind != KIND_EXTERNAL:
        base, extra = incoming, existing
    else:
        base, extra = existing, incoming
    return replace(
        base,
        name=base.name or extra.name,
        qualified_name=base.qualified_name or extra.qualified_name,
        file_path=base.file_path or extra.file_path,
        symbol_type=base.symbol_type or extra.symbol_type,
        language=base.language if base.language != "unknown" else extra.language,
        is_test=base.is_test or extra.is_test,
        is_exported=base.is_exported or extra.is_exported,
        loc=max(base.loc, extra.loc),
        complexity=max(base.complexity, extra.complexity),
        line=base.line or extra.line,
        attrs={**extra.attrs, **base.attrs},
    )


def _merge_edges(existing: GraphEdge, incoming: GraphEdge) -> GraphEdge:
    """Merge two identical ``(source, target, type)`` edges.

    Keeps the **maximum confidence** and the **first line**, ORs ``resolved`` and counts
    the merge in ``attrs["occurrences"]`` so call frequency survives de-duplication.
    """
    attrs = {**incoming.attrs, **existing.attrs}
    attrs["occurrences"] = existing.occurrences + incoming.occurrences
    return replace(
        existing,
        confidence=max(existing.confidence, incoming.confidence),
        line=existing.line if existing.line is not None else incoming.line,
        resolved=existing.resolved or incoming.resolved,
        attrs=attrs,
    )


def _placeholder_node(identifier: str) -> GraphNode:
    """Build a minimal node for an id referenced by an edge but never declared."""
    kind = _infer_kind(identifier)
    if kind == KIND_FILE:
        path = identifier[len(FILE_NODE_PREFIX) :]
        return GraphNode(id=identifier, kind=kind, file_path=path, symbol_type="module")
    if kind == KIND_EXTERNAL:
        return GraphNode(
            id=identifier,
            kind=kind,
            is_exported=True,
            complexity=0,
            attrs={"synthetic": True},
        )
    return GraphNode(id=identifier, kind=kind, attrs={"synthetic": True})


def _copy_node(node: GraphNode) -> GraphNode:
    """Return a detached copy of ``node`` (its ``attrs`` dict is copied too)."""
    return replace(node, attrs=dict(node.attrs))


def _copy_edge(edge: GraphEdge) -> GraphEdge:
    """Return a detached copy of ``edge`` (its ``attrs`` dict is copied too)."""
    return replace(edge, attrs=dict(edge.attrs))


# ---------------------------------------------------------------------------
# Fallback multi-digraph (used only when networkx is not installed)
# ---------------------------------------------------------------------------


class _MiniMultiDiGraph:
    """A tiny stand-in for ``networkx.MultiDiGraph``.

    Implements exactly the surface :class:`DependencyGraph` uses. It exists so that a
    missing networkx degrades the analyzer's *algorithms* rather than breaking every
    import of the package.
    """

    __slots__ = ("_nodes", "_pred", "_succ")

    def __init__(self) -> None:
        self._nodes: dict[str, dict[str, Any]] = {}
        self._succ: dict[str, dict[str, dict[Any, dict[str, Any]]]] = {}
        self._pred: dict[str, dict[str, dict[Any, dict[str, Any]]]] = {}

    def add_node(self, node: str, **attrs: Any) -> None:
        """Add ``node`` (idempotent) and update its attribute dict."""
        self._nodes.setdefault(node, {}).update(attrs)
        self._succ.setdefault(node, {})
        self._pred.setdefault(node, {})

    def add_edge(self, source: str, target: str, key: Any = None, **attrs: Any) -> Any:
        """Add or replace the ``(source, target, key)`` edge."""
        self.add_node(source)
        self.add_node(target)
        self._succ[source].setdefault(target, {})[key] = attrs
        self._pred[target].setdefault(source, {})[key] = attrs
        return key

    def has_node(self, node: str) -> bool:
        """True when ``node`` exists."""
        return node in self._nodes

    def get_edge_data(self, source: str, target: str, key: Any = None) -> Any:
        """Return the attribute dict of one edge, or ``None``."""
        bucket = self._succ.get(source, {}).get(target)
        if bucket is None:
            return None
        return bucket.get(key) if key is not None else dict(bucket)

    def number_of_nodes(self) -> int:
        """Number of nodes."""
        return len(self._nodes)

    def number_of_edges(self) -> int:
        """Number of edges, counting parallel edges separately."""
        return sum(len(keys) for targets in self._succ.values() for keys in targets.values())

    def successors(self, node: str) -> Iterator[str]:
        """Iterate over the direct successors of ``node``."""
        return iter(self._succ.get(node, {}))

    def predecessors(self, node: str) -> Iterator[str]:
        """Iterate over the direct predecessors of ``node``."""
        return iter(self._pred.get(node, {}))

    def out_edges(self, node: str, keys: bool = False, data: bool = False) -> list[Any]:
        """Return the outgoing edges of ``node`` as networkx-shaped tuples."""
        return [
            self._tuple(node, target, key, payload, keys, data)
            for target, bucket in self._succ.get(node, {}).items()
            for key, payload in bucket.items()
        ]

    def in_edges(self, node: str, keys: bool = False, data: bool = False) -> list[Any]:
        """Return the incoming edges of ``node`` as networkx-shaped tuples."""
        return [
            self._tuple(source, node, key, payload, keys, data)
            for source, bucket in self._pred.get(node, {}).items()
            for key, payload in bucket.items()
        ]

    def edges(self, keys: bool = False, data: bool = False) -> list[Any]:
        """Return every edge as networkx-shaped tuples."""
        return [
            self._tuple(source, target, key, payload, keys, data)
            for source, targets in self._succ.items()
            for target, bucket in targets.items()
            for key, payload in bucket.items()
        ]

    @staticmethod
    def _tuple(
        source: str,
        target: str,
        key: Any,
        payload: dict[str, Any],
        keys: bool,
        data: bool,
    ) -> Any:
        """Shape one edge tuple the way networkx would for the given flags."""
        item: list[Any] = [source, target]
        if keys:
            item.append(key)
        if data:
            item.append(payload)
        return tuple(item)

    def __contains__(self, node: object) -> bool:
        return node in self._nodes

    def __iter__(self) -> Iterator[str]:
        return iter(self._nodes)

    def __len__(self) -> int:
        return len(self._nodes)


def _new_backing_graph() -> Any:
    """Return a fresh ``networkx.MultiDiGraph``, or the fallback store."""
    if HAS_NETWORKX:
        return nx.MultiDiGraph()
    return _MiniMultiDiGraph()


# ---------------------------------------------------------------------------
# The graph
# ---------------------------------------------------------------------------


class DependencyGraph:
    """A directed multigraph of files, symbols and external dependencies.

    Edges point **from the dependent to the dependency** (see the convention block at the
    top of this module). Parallel edges are keyed by relationship type, so at most one
    edge exists per ``(source, target, type)``; re-adding one merges it.

    Example:
        >>> graph = DependencyGraph()
        >>> _ = graph.add_node(GraphNode(id="a.py::caller"))
        >>> _ = graph.add_node(GraphNode(id="b.py::callee"))
        >>> _ = graph.add_edge(GraphEdge(source="a.py::caller", target="b.py::callee",
        ...                             type="calls"))
        >>> graph.predecessors("b.py::callee")   # who breaks if callee changes
        ['a.py::caller']
        >>> graph.successors("a.py::caller")     # what caller relies on
        ['b.py::callee']
    """

    __slots__ = ("_graph", "_nodes")

    def __init__(self) -> None:
        self._graph: Any = _new_backing_graph()
        self._nodes: dict[str, GraphNode] = {}

    # -- introspection ----------------------------------------------------

    @property
    def raw(self) -> Any:
        """The backing ``networkx.MultiDiGraph`` (read-only escape hatch for algorithms).

        Mutating it directly desynchronises :meth:`get_node`; use :meth:`add_node` and
        :meth:`add_edge` instead.
        """
        return self._graph

    @property
    def node_count(self) -> int:
        """Number of nodes in the graph."""
        return len(self._nodes)

    @property
    def edge_count(self) -> int:
        """Number of distinct ``(source, target, type)`` edges."""
        return int(self._graph.number_of_edges())

    def has_node(self, node_id_: str) -> bool:
        """True when a node with this id exists."""
        return node_id_ in self._nodes

    def get_node(self, node_id_: str) -> GraphNode | None:
        """Return the node with this id, or ``None``.

        The stored instance is returned (not a copy) so callers may annotate
        ``node.attrs`` in place; :meth:`subgraph` and :meth:`filter_edges` copy.
        """
        return self._nodes.get(node_id_)

    def nodes(self) -> list[GraphNode]:
        """Return every node in insertion order."""
        return list(self._nodes.values())

    def node_ids(self) -> list[str]:
        """Return every node id in insertion order."""
        return list(self._nodes)

    def edges(self, types: Iterable[str] | str | None = None) -> list[GraphEdge]:
        """Return every edge, optionally filtered by relationship type."""
        wanted = _normalize_types(types)
        result: list[GraphEdge] = []
        for _source, _target, key, data in self._graph.edges(keys=True, data=True):
            if wanted is not None and key not in wanted:
                continue
            edge = data.get("edge")
            if edge is not None:
                result.append(edge)
        return result

    # -- mutation ---------------------------------------------------------

    def add_node(self, node: GraphNode) -> GraphNode:
        """Insert ``node``, merging it into an existing node with the same id.

        Merging promotes an ``external`` placeholder to a real declaration and keeps the
        richer value of every field, so builder ordering never matters.

        Returns:
            The node now stored under ``node.id``.
        """
        existing = self._nodes.get(node.id)
        stored = node if existing is None else _merge_nodes(existing, node)
        self._nodes[stored.id] = stored
        self._graph.add_node(stored.id, kind=stored.kind)
        return stored

    def add_edge(self, edge: GraphEdge) -> GraphEdge:
        """Insert ``edge``, de-duplicating on ``(source, target, type)``.

        Missing endpoints are created as placeholder nodes so an edge is never dropped
        for pointing at something the caller has not registered yet.

        Returns:
            The edge now stored for this ``(source, target, type)``.
        """
        if not edge.source or not edge.target:
            logger.debug("ignoring edge with an empty endpoint: %r", edge)
            return edge
        self._ensure_node(edge.source)
        self._ensure_node(edge.target)
        existing = self._get_edge(edge.source, edge.target, edge.type)
        stored = edge if existing is None else _merge_edges(existing, edge)
        self._graph.add_edge(
            stored.source,
            stored.target,
            key=stored.type,
            edge=stored,
            type=stored.type,
            confidence=stored.confidence,
            resolved=stored.resolved,
            weight=stored.confidence,
        )
        return stored

    def update_node_attrs(self, node_id_: str, **attrs: Any) -> GraphNode | None:
        """Merge ``attrs`` into a node's ``attrs`` dict; returns the node or ``None``."""
        node = self._nodes.get(node_id_)
        if node is None:
            return None
        node.attrs.update(attrs)
        return node

    def _ensure_node(self, node_id_: str) -> GraphNode:
        """Return the node with this id, creating a placeholder when it is unknown."""
        node = self._nodes.get(node_id_)
        if node is not None:
            return node
        return self.add_node(_placeholder_node(node_id_))

    def _get_edge(self, source: str, target: str, edge_type: str) -> GraphEdge | None:
        """Return the stored edge for one ``(source, target, type)`` triple, or ``None``."""
        try:
            data = self._graph.get_edge_data(source, target, edge_type)
        except Exception:  # pragma: no cover - defensive, backend-specific
            return None
        if not isinstance(data, Mapping):
            return None
        edge = data.get("edge")
        return edge if isinstance(edge, GraphEdge) else None

    # -- neighbourhood ----------------------------------------------------

    def out_edges(
        self, node_id_: str, types: Iterable[str] | str | None = None
    ) -> list[GraphEdge]:
        """Return the edges leaving ``node_id_`` — the things it depends on."""
        return self._incident(node_id_, types, outgoing=True)

    def in_edges(self, node_id_: str, types: Iterable[str] | str | None = None) -> list[GraphEdge]:
        """Return the edges entering ``node_id_`` — the things that depend on it."""
        return self._incident(node_id_, types, outgoing=False)

    def _incident(
        self,
        node_id_: str,
        types: Iterable[str] | str | None,
        *,
        outgoing: bool,
    ) -> list[GraphEdge]:
        """Shared implementation of :meth:`out_edges` / :meth:`in_edges`."""
        if node_id_ not in self._nodes:
            return []
        wanted = _normalize_types(types)
        try:
            raw = (
                self._graph.out_edges(node_id_, keys=True, data=True)
                if outgoing
                else self._graph.in_edges(node_id_, keys=True, data=True)
            )
        except Exception:  # pragma: no cover - defensive, backend-specific
            return []
        result: list[GraphEdge] = []
        for _source, _target, key, data in raw:
            if wanted is not None and key not in wanted:
                continue
            edge = data.get("edge")
            if edge is not None:
                result.append(edge)
        return result

    def successors(self, node_id_: str, types: Iterable[str] | str | None = None) -> list[str]:
        """Return the sorted ids this node depends on (**what X relies on**)."""
        return sorted({edge.target for edge in self.out_edges(node_id_, types)})

    def predecessors(self, node_id_: str, types: Iterable[str] | str | None = None) -> list[str]:
        """Return the sorted ids that depend on this node (**who X affects**)."""
        return sorted({edge.source for edge in self.in_edges(node_id_, types)})

    def neighbours(self, node_id_: str, types: Iterable[str] | str | None = None) -> list[str]:
        """Return the sorted ids linked to this node in either direction."""
        return sorted(set(self.successors(node_id_, types)) | set(self.predecessors(node_id_, types)))

    # -- derived graphs ---------------------------------------------------

    def subgraph(self, node_ids: Iterable[str]) -> DependencyGraph:
        """Return the induced subgraph over ``node_ids`` as a new, detached graph.

        Only edges whose *both* endpoints are inside the selection are kept. Nodes and
        edges are copied, so annotating the result never mutates this graph.
        """
        wanted = {identifier for identifier in node_ids if identifier in self._nodes}
        result = DependencyGraph()
        for identifier, node in self._nodes.items():
            if identifier in wanted:
                result.add_node(_copy_node(node))
        for edge in self.edges():
            if edge.source in wanted and edge.target in wanted:
                result.add_edge(_copy_edge(edge))
        return result

    def filter_edges(self, types: Iterable[str] | str | None) -> DependencyGraph:
        """Return a copy of this graph keeping every node but only ``types`` edges."""
        wanted = _normalize_types(types)
        result = DependencyGraph()
        for node in self._nodes.values():
            result.add_node(_copy_node(node))
        for edge in self.edges():
            if wanted is None or edge.type in wanted:
                result.add_edge(_copy_edge(edge))
        return result

    def copy(self) -> DependencyGraph:
        """Return a detached deep-enough copy of this graph."""
        return self.filter_edges(None)

    def merge(self, other: DependencyGraph) -> DependencyGraph:
        """Add every node and edge of ``other`` into this graph and return ``self``."""
        for node in other.nodes():
            self.add_node(_copy_node(node))
        for edge in other.edges():
            self.add_edge(_copy_edge(edge))
        return self

    # -- serialisation ----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Return ``{"nodes": [...], "edges": [...]}`` — JSON round-trippable."""
        return {
            "nodes": [node.to_dict() for node in self.nodes()],
            "edges": [edge.to_dict() for edge in self.edges()],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DependencyGraph:
        """Rebuild a graph from :meth:`to_dict` output (or from database rows).

        Malformed entries are logged and skipped rather than aborting the rebuild.
        """
        graph = cls()
        for raw_node in data.get("nodes") or ():
            if not isinstance(raw_node, Mapping):
                continue
            try:
                graph.add_node(GraphNode.from_dict(raw_node))
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("skipping malformed graph node %r: %s", raw_node, exc)
        for raw_edge in data.get("edges") or ():
            if not isinstance(raw_edge, Mapping):
                continue
            try:
                graph.add_edge(GraphEdge.from_dict(raw_edge))
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("skipping malformed graph edge %r: %s", raw_edge, exc)
        return graph

    # -- dunders ----------------------------------------------------------

    def __contains__(self, node_id_: object) -> bool:
        return isinstance(node_id_, str) and node_id_ in self._nodes

    def __iter__(self) -> Iterator[str]:
        return iter(self._nodes)

    def __len__(self) -> int:
        return len(self._nodes)

    def __repr__(self) -> str:
        return f"<DependencyGraph nodes={self.node_count} edges={self.edge_count}>"


# ---------------------------------------------------------------------------
# Views used by the algorithm modules
# ---------------------------------------------------------------------------


def adjacency(
    graph: DependencyGraph,
    types: Iterable[str] | str | None = None,
    *,
    reverse: bool = False,
    include_self_loops: bool = True,
) -> dict[str, list[str]]:
    """Return a plain ``{node_id: [neighbour, ...]}`` view of the graph.

    Args:
        graph: The graph to project.
        types: Optional relationship-type filter.
        reverse: When True the edges are flipped, giving the *dependents* direction.
        include_self_loops: When False, ``A -> A`` edges are dropped (recursive functions
            and self-referential modules are not interesting cycles).

    Returns:
        A mapping that contains **every** node id (isolated nodes map to an empty list)
        with sorted, de-duplicated neighbours — so downstream algorithms are deterministic.
    """
    buckets: dict[str, set[str]] = {identifier: set() for identifier in graph.node_ids()}
    for edge in graph.edges(types):
        source, target = (edge.target, edge.source) if reverse else (edge.source, edge.target)
        if source == target and not include_self_loops:
            continue
        buckets.setdefault(source, set()).add(target)
        buckets.setdefault(target, set())
    return {identifier: sorted(targets) for identifier, targets in buckets.items()}


def to_networkx_digraph(
    graph: DependencyGraph,
    types: Iterable[str] | str | None = None,
    *,
    include_self_loops: bool = True,
) -> Any | None:
    """Collapse the multigraph into a simple ``networkx.DiGraph`` for algorithms.

    Parallel edges of different types between the same pair are merged into one edge
    whose ``weight`` is the highest confidence and whose ``types`` attribute lists the
    merged relationship types.

    Returns:
        A ``networkx.DiGraph``, or ``None`` when networkx is not installed (every caller
        must have a non-networkx fallback).
    """
    if not HAS_NETWORKX:
        return None
    digraph = nx.DiGraph()
    for identifier in graph.node_ids():
        digraph.add_node(identifier)
    for edge in graph.edges(types):
        if edge.source == edge.target and not include_self_loops:
            continue
        if digraph.has_edge(edge.source, edge.target):
            data = digraph[edge.source][edge.target]
            data["weight"] = max(float(data.get("weight", 0.0)), edge.confidence)
            merged: list[str] = list(data.get("types", []))
            if edge.type not in merged:
                merged.append(edge.type)
            data["types"] = merged
        else:
            digraph.add_edge(
                edge.source, edge.target, weight=edge.confidence, types=[edge.type]
            )
    return digraph
