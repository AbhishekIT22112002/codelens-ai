from __future__ import annotations

# Coupling metrics over the CodeLens dependency graph.
#
# These are Robert Martin's package metrics applied at two granularities:
#
#   Ca  afferent coupling   how many distinct things depend on this unit  (fan-in)
#   Ce  efferent coupling   how many distinct things this unit depends on (fan-out)
#   I   instability         Ce / (Ca + Ce)   0 = maximally stable, 1 = maximally unstable
#   A   abstractness        abstract types / all types in the unit
#   D   distance            |A + I - 1|      distance from the "main sequence"
#
# The interesting reading is D: a concrete unit that everything depends on (A=0, I=0,
# D=1) is painful to change, and an abstract unit that depends on everything (A=1, I=1,
# D=1) is useless indirection. Both show up as findings.
#
# The graph is accessed through duck typing rather than by importing
# `codelens_analyzer.graph.model`, for three reasons: this module must keep working when
# networkx is not installed, it must not create an import cycle with the graph package,
# and it must tolerate the graph facade being either a `DependencyGraph` wrapper or a bare
# `networkx.MultiDiGraph`. Anything it cannot understand yields an empty result and a
# warning — never an exception.
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..models import FILE_NODE_PREFIX, NODE_ID_SEPARATOR, ParsedSymbol

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_EXCLUDED_EDGE_TYPES",
    "CouplingMetrics",
    "abstractness",
    "coupling_metrics",
    "file_coupling",
    "god_objects",
    "unstable_dependencies",
]

#: Relationship types that describe containment rather than dependency. A ``DEFINES`` edge
#: from a file node to each of its symbols would give every symbol a phantom dependant and
#: make instability meaningless, so those edges are ignored by default.
DEFAULT_EXCLUDED_EDGE_TYPES: frozenset[str] = frozenset({"defines", "contains", "declares"})

#: Symbol types that are abstract by construction.
_ABSTRACT_SYMBOL_TYPES: frozenset[str] = frozenset(
    {"interface", "type_alias", "protocol", "abstract_class"}
)

#: Symbol types that count as a "type" for the abstractness denominator.
_TYPE_SYMBOL_TYPES: frozenset[str] = frozenset(
    {"class", "interface", "enum", "type_alias", "protocol", "abstract_class"}
)

#: Base classes / decorators that make a class abstract.
_ABSTRACT_MARKERS: frozenset[str] = frozenset(
    {"abc", "abstract", "abstractmethod", "abstractclass", "abc.abc", "protocol", "typing.protocol"}
)


@dataclass(slots=True)
class CouplingMetrics:
    """Coupling of one graph unit — a symbol node or an aggregated file.

    Attributes:
        afferent: Ca, the number of distinct units that depend on this one.
        efferent: Ce, the number of distinct units this one depends on.
        instability: ``Ce / (Ca + Ce)`` in ``0..1``; ``0.0`` for an isolated unit.
        abstractness: ``A`` in ``0..1`` — abstract types over all types in the unit.
        distance_from_main_sequence: ``|A + I - 1|`` in ``0..1``; lower is healthier.
        fan_in: Incoming dependency edges, counted per distinct source.
        fan_out: Outgoing dependency edges, counted per distinct target.
    """

    afferent: int = 0
    efferent: int = 0
    instability: float = 0.0
    abstractness: float = 0.0
    distance_from_main_sequence: float = 0.0
    fan_in: int = 0
    fan_out: int = 0

    @classmethod
    def build(cls, *, afferent: int, efferent: int, abstractness: float = 0.0) -> CouplingMetrics:
        """Create metrics from raw degrees, deriving instability and distance."""
        ca = max(0, int(afferent))
        ce = max(0, int(efferent))
        total = ca + ce
        instability = (ce / total) if total else 0.0
        abstract = min(1.0, max(0.0, float(abstractness)))
        return cls(
            afferent=ca,
            efferent=ce,
            instability=round(instability, 4),
            abstractness=round(abstract, 4),
            distance_from_main_sequence=round(abs(abstract + instability - 1.0), 4),
            fan_in=ca,
            fan_out=ce,
        )

    @property
    def is_stable(self) -> bool:
        """True when more units depend on this one than it depends on."""
        return self.instability < 0.5

    @property
    def total_coupling(self) -> int:
        """Sum of afferent and efferent coupling."""
        return self.afferent + self.efferent


# ---------------------------------------------------------------------------
# Graph access (duck typed)
# ---------------------------------------------------------------------------


class _GraphView:
    """A read-only, binding-agnostic snapshot of a dependency graph."""

    __slots__ = ("nodes", "attrs", "edges")

    def __init__(
        self,
        nodes: list[str],
        attrs: dict[str, dict[str, Any]],
        edges: list[tuple[str, str, str]],
    ) -> None:
        self.nodes = nodes
        self.attrs = attrs
        self.edges = edges


def _enum_value(value: Any) -> str:
    """Return the plain string behind a str-enum, a string, or anything else."""
    if value is None:
        return ""
    inner = getattr(value, "value", value)
    return str(inner).strip().lower()


def _underlying_graph(graph: Any) -> Any | None:
    """Return the networkx-like object inside ``graph`` (or ``graph`` itself)."""
    if graph is None:
        return None
    for attribute in ("nx", "nx_graph", "_graph", "_nx", "digraph", "g", "graph"):
        candidate = getattr(graph, attribute, None)
        if candidate is None or candidate is graph:
            continue
        if hasattr(candidate, "nodes") and hasattr(candidate, "edges"):
            return candidate
    if hasattr(graph, "nodes") and hasattr(graph, "edges"):
        return graph
    return None


def _collect_nodes(source: Any) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Return the node ids and their attribute dictionaries."""
    nodes: list[str] = []
    attrs: dict[str, dict[str, Any]] = {}
    raw = source.nodes
    items: Any = None
    if callable(raw):
        try:
            items = raw(data=True)
        except TypeError:
            items = raw()
    else:
        try:
            items = raw(data=True)  # networkx NodeView is callable
        except TypeError:
            items = raw

    for item in items or ():
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], Mapping):
            identifier, data = str(item[0]), dict(item[1])
        else:
            identifier, data = str(item), {}
        nodes.append(identifier)
        attrs[identifier] = data
    return nodes, attrs


def _collect_edges(source: Any) -> list[tuple[str, str, str]]:
    """Return ``(source_id, target_id, relationship_type)`` for every edge."""
    raw = source.edges
    items: Any = None
    if callable(raw):
        try:
            items = raw(data=True)
        except TypeError:
            items = raw()
    else:
        items = raw

    edges: list[tuple[str, str, str]] = []
    for item in items or ():
        if not isinstance(item, tuple | list) or len(item) < 2:
            continue
        head, tail = str(item[0]), str(item[1])
        data = item[-1] if len(item) > 2 and isinstance(item[-1], Mapping) else {}
        edge_type = ""
        for key in ("type", "relationship", "relationship_type", "kind", "label"):
            if key in data:
                edge_type = _enum_value(data[key])
                break
        edges.append((head, tail, edge_type))
    return edges


def _view(graph: Any) -> _GraphView | None:
    """Snapshot ``graph`` into a :class:`_GraphView`, or ``None`` when unusable."""
    underlying = _underlying_graph(graph)
    if underlying is None:
        logger.warning(
            "coupling metrics received %s, which exposes no nodes/edges; returning nothing",
            type(graph).__name__,
        )
        return None
    try:
        nodes, attrs = _collect_nodes(underlying)
        edges = _collect_edges(underlying)
    except Exception:
        logger.exception("could not read the dependency graph; returning no coupling metrics")
        return None
    return _GraphView(nodes, attrs, edges)


def _is_file_node(identifier: str) -> bool:
    """True for the ``"file::path"`` nodes produced by the graph builder."""
    return identifier.startswith(FILE_NODE_PREFIX)


def _file_of(identifier: str) -> str:
    """Return the repository-relative file path a node belongs to."""
    if _is_file_node(identifier):
        return identifier[len(FILE_NODE_PREFIX) :]
    head, separator, _tail = identifier.partition(NODE_ID_SEPARATOR)
    return head if separator else ""


def _node_kind(attrs: Mapping[str, Any]) -> str:
    """Return the symbol type recorded on a graph node (``""`` when unknown)."""
    for key in ("symbol_type", "type", "node_type", "kind"):
        if key in attrs:
            value = _enum_value(attrs[key])
            if value:
                return value
    for key in ("node", "symbol", "data"):
        holder = attrs.get(key)
        if holder is None:
            continue
        for attribute in ("symbol_type", "type", "kind"):
            value = _enum_value(getattr(holder, attribute, None))
            if value:
                return value
    return ""


def _node_abstractness(attrs: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(is_type, is_abstract)`` for one graph node."""
    kind = _node_kind(attrs)
    if kind not in _TYPE_SYMBOL_TYPES:
        return (False, False)
    if kind in _ABSTRACT_SYMBOL_TYPES:
        return (True, True)
    if bool(attrs.get("is_abstract")):
        return (True, True)
    markers: list[str] = []
    for key in ("decorators", "bases", "extends", "implements"):
        value = attrs.get(key)
        if isinstance(value, str):
            markers.append(value)
        elif isinstance(value, Iterable):
            markers.extend(str(entry) for entry in value)
    for marker in markers:
        cleaned = marker.strip().lower().lstrip("@")
        if cleaned in _ABSTRACT_MARKERS or cleaned.rsplit(".", 1)[-1] in _ABSTRACT_MARKERS:
            return (True, True)
    return (True, False)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def coupling_metrics(
    graph: Any,
    *,
    exclude_types: Iterable[str] = DEFAULT_EXCLUDED_EDGE_TYPES,
) -> dict[str, CouplingMetrics]:
    """Compute coupling for every **symbol** node of the dependency graph.

    Afferent and efferent coupling are counted per *distinct* neighbour, so ten calls from
    one function to another still count as one unit of coupling. Self-loops (recursion) are
    ignored, and containment edges (``defines`` and friends) are excluded by default —
    otherwise every symbol would inherit a dependant from its own file node.

    At symbol granularity ``fan_in == afferent`` and ``fan_out == efferent``; the pairs
    diverge only in :func:`file_coupling`, where fan-in/fan-out count edges crossing the
    file boundary.

    Args:
        graph: A ``DependencyGraph`` or a bare ``networkx`` graph whose node ids follow
            :func:`codelens_analyzer.models.node_id`.
        exclude_types: Relationship type values to ignore.

    Returns:
        ``{symbol_node_id: CouplingMetrics}``; ``{}`` when the graph cannot be read.
    """
    view = _view(graph)
    if view is None:
        return {}

    excluded = {str(value).strip().lower() for value in exclude_types}
    incoming: dict[str, set[str]] = {}
    outgoing: dict[str, set[str]] = {}
    for head, tail, edge_type in view.edges:
        if edge_type in excluded or head == tail:
            continue
        if _is_file_node(head) or _is_file_node(tail):
            continue
        outgoing.setdefault(head, set()).add(tail)
        incoming.setdefault(tail, set()).add(head)

    results: dict[str, CouplingMetrics] = {}
    for identifier in view.nodes:
        if _is_file_node(identifier):
            continue
        attrs = view.attrs.get(identifier, {})
        _is_type, is_abstract = _node_abstractness(attrs)
        results[identifier] = CouplingMetrics.build(
            afferent=len(incoming.get(identifier, ())),
            efferent=len(outgoing.get(identifier, ())),
            abstractness=1.0 if is_abstract else 0.0,
        )
    logger.debug("computed coupling for %d symbol nodes", len(results))
    return results


def file_coupling(
    graph: Any,
    *,
    exclude_types: Iterable[str] = DEFAULT_EXCLUDED_EDGE_TYPES,
) -> dict[str, CouplingMetrics]:
    """Aggregate coupling per file.

    Every symbol-to-symbol edge is projected onto the files that declare its endpoints;
    edges inside one file are dropped, because a file cannot be coupled to itself. Both
    file nodes (``"file::path"``) and symbol nodes contribute, so a graph that carries
    file-level ``imports`` edges is aggregated consistently with one that does not.

    Abstractness is the share of the file's declared types that are interfaces, protocols,
    type aliases or abstract classes — the same definition as :func:`abstractness`, read
    from graph node attributes instead of from parsed symbols.

    Args:
        graph: A ``DependencyGraph`` or a bare ``networkx`` graph.
        exclude_types: Relationship type values to ignore.

    Returns:
        ``{file_path: CouplingMetrics}`` keyed by **repository-relative path** — without
        the ``"file::"`` prefix, so the result drops straight into the hotspot ranker.
    """
    view = _view(graph)
    if view is None:
        return {}

    excluded = {str(value).strip().lower() for value in exclude_types}
    incoming: dict[str, set[str]] = {}
    outgoing: dict[str, set[str]] = {}
    types_total: dict[str, int] = {}
    types_abstract: dict[str, int] = {}
    known: set[str] = set()

    for identifier in view.nodes:
        path = _file_of(identifier)
        if not path:
            continue
        known.add(path)
        types_total.setdefault(path, 0)
        types_abstract.setdefault(path, 0)
        if _is_file_node(identifier):
            continue
        is_type, is_abstract = _node_abstractness(view.attrs.get(identifier, {}))
        if is_type:
            types_total[path] += 1
            if is_abstract:
                types_abstract[path] += 1

    for head, tail, edge_type in view.edges:
        if edge_type in excluded:
            continue
        source_path = _file_of(head)
        target_path = _file_of(tail)
        if not source_path or not target_path or source_path == target_path:
            continue
        known.add(source_path)
        known.add(target_path)
        outgoing.setdefault(source_path, set()).add(target_path)
        incoming.setdefault(target_path, set()).add(source_path)

    results: dict[str, CouplingMetrics] = {}
    for path in sorted(known):
        total = types_total.get(path, 0)
        abstract = types_abstract.get(path, 0)
        results[path] = CouplingMetrics.build(
            afferent=len(incoming.get(path, ())),
            efferent=len(outgoing.get(path, ())),
            abstractness=(abstract / total) if total else 0.0,
        )
    logger.debug("computed coupling for %d files", len(results))
    return results


def abstractness(file_symbols: Iterable[ParsedSymbol]) -> float:
    """Return the abstractness ``A`` of a set of parsed symbols.

    ``A = (abstract classes + interfaces) / all declared types``. Interfaces, TypeScript
    type aliases and Python ``Protocol``s are abstract by definition; a class is abstract
    when it inherits ``ABC``/``Protocol`` or carries an ``@abstractmethod``-style decorator.
    Functions, variables and constants are not types and do not appear in either term.

    Args:
        file_symbols: The symbols declared by one file (or any other unit).

    Returns:
        ``0.0`` when the unit declares no types at all — a module of plain functions is
        maximally concrete, which is what ``A = 0`` means.
    """
    total = 0
    abstract = 0
    for symbol in file_symbols or ():
        symbol_type = _enum_value(getattr(symbol, "symbol_type", ""))
        if symbol_type not in _TYPE_SYMBOL_TYPES:
            continue
        total += 1
        if symbol_type in _ABSTRACT_SYMBOL_TYPES:
            abstract += 1
            continue
        markers = [str(entry) for entry in (getattr(symbol, "decorators", None) or [])]
        signature = str(getattr(symbol, "signature", "") or "")
        if signature:
            markers.extend(part.strip() for part in signature.replace("(", ",").split(","))
        for marker in markers:
            cleaned = marker.strip().lower().lstrip("@").rstrip("):")
            if cleaned in _ABSTRACT_MARKERS or cleaned.rsplit(".", 1)[-1] in _ABSTRACT_MARKERS:
                abstract += 1
                break
    if total == 0:
        return 0.0
    return round(abstract / total, 4)


def god_objects(graph: Any, *, min_fan_in: int = 20) -> list[str]:
    """Return the symbol nodes that too much of the repository depends on.

    A "god object" here is a node whose afferent coupling reaches ``min_fan_in``: changing
    it puts every one of those dependants at risk, which is exactly the blast radius the
    risk engine prices in. Results are ordered by total coupling (fan-in first) so the
    worst offender leads.

    Args:
        graph: A ``DependencyGraph`` or a bare ``networkx`` graph.
        min_fan_in: Inclusive threshold on the number of distinct dependants.

    Returns:
        Graph node ids, most-coupled first; ``[]`` when nothing qualifies.
    """
    threshold = max(1, int(min_fan_in))
    metrics = coupling_metrics(graph)
    candidates = [
        (identifier, value)
        for identifier, value in metrics.items()
        if value.afferent >= threshold
    ]
    candidates.sort(key=lambda item: (-item[1].afferent, -item[1].efferent, item[0]))
    if candidates:
        logger.debug("found %d god objects at fan_in >= %d", len(candidates), threshold)
    return [identifier for identifier, _value in candidates]


def unstable_dependencies(
    metrics: Mapping[str, CouplingMetrics] | Any,
    graph: Any = None,
    *,
    max_source_instability: float = 0.4,
    min_instability_gap: float = 0.2,
    limit: int = 100,
) -> list[tuple[str, str]]:
    """Find stable units that depend on unstable ones — the Stable Dependencies violation.

    A stable unit (many dependants, few dependencies) that reaches down to a volatile one
    inherits its churn: every change to the unstable target risks breaking everything that
    trusted the stable facade. Those edges are the architectural findings worth reporting.

    Args:
        metrics: Either the mapping returned by :func:`coupling_metrics` /
            :func:`file_coupling`, or the graph itself — in which case the metrics are
            computed here and the same object is used to enumerate edges.
        graph: The graph the metrics came from. Required when ``metrics`` is a mapping,
            because a mapping carries no edges.
        max_source_instability: A dependency is only reported when the *source* is at
            least this stable (``I <= max_source_instability``).
        min_instability_gap: Minimum ``I(target) - I(source)`` for the edge to count.
        limit: Maximum number of pairs returned.

    Returns:
        ``[(source_node_id, target_node_id), ...]`` ordered by the size of the instability
        gap, worst first. Empty when no graph is available or nothing violates the rule.
    """
    resolved_metrics: Mapping[str, CouplingMetrics]
    if isinstance(metrics, Mapping):
        resolved_metrics = metrics
        resolved_graph = graph
    else:
        resolved_graph = metrics if graph is None else graph
        resolved_metrics = coupling_metrics(resolved_graph)

    if resolved_graph is None:
        logger.warning("unstable_dependencies needs a graph to enumerate edges; returning []")
        return []

    view = _view(resolved_graph)
    if view is None:
        return []

    keyed_by_file = any(not _is_file_node(key) and NODE_ID_SEPARATOR not in key
                        for key in resolved_metrics)
    seen: set[tuple[str, str]] = set()
    violations: list[tuple[float, str, str]] = []
    for head, tail, edge_type in view.edges:
        if edge_type in DEFAULT_EXCLUDED_EDGE_TYPES:
            continue
        source_key = _file_of(head) if keyed_by_file else head
        target_key = _file_of(tail) if keyed_by_file else tail
        if not source_key or not target_key or source_key == target_key:
            continue
        source = resolved_metrics.get(source_key)
        target = resolved_metrics.get(target_key)
        if source is None or target is None:
            continue
        gap = target.instability - source.instability
        if source.instability > max_source_instability or gap < min_instability_gap:
            continue
        pair = (source_key, target_key)
        if pair in seen:
            continue
        seen.add(pair)
        violations.append((gap, source_key, target_key))

    violations.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [(source, target) for _gap, source, target in violations[: max(0, int(limit))]]
