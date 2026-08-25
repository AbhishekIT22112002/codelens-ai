"""Deterministic rule findings — the facts CodeLens can prove without an LLM.

Everything in this module is derived from the parser, the resolved dependency graph, the
diff and the static-analysis tools. Nothing here guesses. That is the point: by the time
the model runs (ADR-0008) the *findings* already exist, and the model's job is to explain
and prioritise them. With ``LLM_PROVIDER=mock`` these rules are the entire review, and
they are still useful.

Every rule returns :class:`~app.schemas.finding.FindingCreate` objects carrying:

* an explicit ``confidence`` — never a default, always justified by how the finding was
  derived (a measured cyclomatic complexity is a fact; a caller reached over a
  low-confidence import edge is not);
* ``evidence`` naming **real** files and lines, so ADR-0009's evidence validation and
  line-scope filter have something to check the claim against;
* a ``dedupe_key`` computed the same way for every source, so a rule finding and a later
  LLM finding about the same problem collapse into one comment.

The headline rule is :func:`breaking_change_findings`: it is the one that answers "this
function's signature changed and three of its four callers were updated" — a claim no
diff-reading tool and no language model can make, because it needs a resolved call graph.

**Input tolerance.** These rules sit downstream of several producers
(``services/analysis/*``), and are also re-run against persisted JSONB when an analysis is
replayed. Every input is therefore read through a normaliser
(:func:`changed_paths`, :func:`changed_lines`, :class:`ImpactIndex`,
:func:`normalise_changed_symbols`) that accepts dataclasses, Pydantic models and plain
dicts alike. A shape a rule cannot understand yields no findings and a log line — never an
exception, because :func:`run_all_rules` must always return whatever the other rules found.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app.core.logging import get_logger
from app.core.metrics import record_finding
from app.models.enums import (
    SEVERITY_ORDER,
    FindingCategory,
    FindingSource,
    RelationshipType,
    Severity,
)
from app.schemas.finding import FindingCreate, coerce_severity
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.analysis.signals import AnalysisSignals

__all__ = [
    "CALLER_EDGE_TYPES",
    "COMPLEXITY_DELTA_THRESHOLD",
    "COMPLEXITY_THRESHOLD",
    "HOTSPOT_PERCENTILE",
    "LINE_CONTEXT",
    "MAX_FINDINGS_PER_RULE",
    "ChangedSymbol",
    "FindingScope",
    "GraphEdgeView",
    "GraphNodeView",
    "ImpactIndex",
    "breaking_change_findings",
    "changed_lines",
    "changed_paths",
    "complexity_findings",
    "cycle_findings",
    "dedupe_key",
    "deleted_symbol_findings",
    "hotspot_findings",
    "missing_test_findings",
    "normalise_changed_symbols",
    "run_all_rules",
    "security_findings_from_tools",
]

logger = get_logger(__name__)


# ======================================================================================
# Thresholds and confidences
# ======================================================================================

#: Cyclomatic complexity above which a changed symbol is reported. McCabe's original
#: guidance is "10 = consider refactoring, 20 = high risk"; 15 sits between them, which in
#: practice reports the genuinely gnarly functions without flagging every parser.
COMPLEXITY_THRESHOLD: int = 15

#: Increase in cyclomatic complexity within one pull request that is reported on its own,
#: even when the absolute value is still moderate. Five new branches in one change is a
#: step-change in how hard the function is to hold in your head.
COMPLEXITY_DELTA_THRESHOLD: int = 5

#: A changed file is called a hotspot when its score sits in this top fraction of the
#: repository's distribution (the top decile).
HOTSPOT_PERCENTILE: float = 0.90

#: Absolute hotspot score used when the caller cannot supply a repository-wide
#: distribution to take a percentile of.
HOTSPOT_ABSOLUTE_FLOOR: float = 70.0

#: Files needed before a percentile is meaningful; below this the absolute floor is used.
_MIN_DISTRIBUTION: int = 10

#: Lines of context around a changed line within which a tool finding is still considered
#: "on the diff" (matches the line-scope filter in ADR-0009).
LINE_CONTEXT: int = 3

#: Per-rule cap. ADR-0009 caps what reaches GitHub; this caps what reaches the database,
#: so one pathological pull request cannot write ten thousand rows.
MAX_FINDINGS_PER_RULE: int = 25

#: Evidence lines per finding. Enough to prove the claim, few enough to read.
MAX_EVIDENCE: int = 8

#: Edge types that make the *source* node a caller/user of the *target* node. Edges point
#: from dependent to dependency (see ``codelens_analyzer.graph.model``), so a symbol's
#: callers are the sources of its incoming edges.
CALLER_EDGE_TYPES: frozenset[str] = frozenset(
    {
        RelationshipType.CALLS.value,
        RelationshipType.USES.value,
        RelationshipType.IMPORTS.value,
        RelationshipType.EXTENDS.value,
        RelationshipType.IMPLEMENTS.value,
        RelationshipType.TESTS.value,
    }
)

# Confidence constants. Each is a statement about how the finding was derived.
_CONF_BREAKING_RESOLVED = 0.95  # every caller resolved by the graph
_CONF_BREAKING_UNRESOLVED = 0.60  # signature change reported, callers not resolvable
_CONF_DELETED_SYMBOL = 0.90
_CONF_MISSING_TEST = 0.85
_CONF_COMPLEXITY = 0.90  # a measurement, not an inference
_CONF_CYCLE_NEW = 0.85
_CONF_CYCLE_EXISTING = 0.75
_CONF_HOTSPOT = 0.80
_CONF_TOOL_AUDIT = 0.95  # a lockfile advisory is a fact
_CONF_TOOL_SEMGREP = 0.85
_CONF_TOOL_OTHER = 0.80

#: Tools whose findings are advisory database lookups rather than heuristics.
_AUDIT_TOOLS: frozenset[str] = frozenset({"npm-audit", "npm_audit", "pip-audit", "pip_audit"})

#: Tool-finding categories this module treats as security relevant.
_SECURITY_CATEGORIES: frozenset[str] = frozenset(
    {FindingCategory.SECURITY.value, FindingCategory.VULNERABLE_DEPENDENCY.value}
)

_NODE_ID_SEPARATOR = "::"
_FILE_NODE_PREFIX = "file::"
_EXTERNAL_NODE_PREFIX = "external::"
_WORD_RE = re.compile(r"[^a-z0-9]+")


# ======================================================================================
# Scope and identity
# ======================================================================================


@dataclass(frozen=True, slots=True)
class FindingScope:
    """The three ids every :class:`FindingCreate` must carry.

    Passed keyword-only into each rule so that the rules' positional signatures stay about
    *evidence* and never about database plumbing.

    Attributes:
        pr_analysis_id: The ``pr_analyses`` row these findings belong to.
        pull_request_id: The pull request being analysed.
        repository_id: The Git repository, already resolved for the caller's organization
            (ADR-0014 — a rule never resolves a tenant itself).
    """

    pr_analysis_id: UUID
    pull_request_id: UUID
    repository_id: UUID


def dedupe_key(
    category: FindingCategory | str,
    file_path: str,
    line: int | None,
    title: str,
) -> str:
    """Compute the stable identity of a finding.

    The recipe is normative (ADR-0009): category, path, *bucketed* line and normalised
    title. Bucketing the line by ten means a finding that drifts a few lines as the branch
    is rebased still de-duplicates against the comment already posted, while two genuinely
    different problems in the same function stay distinct.

    Args:
        category: The finding category (enum or its string value).
        file_path: Repository-relative path.
        line: 1-based line, or ``None`` for a file-level finding.
        title: The finding headline.

    Returns:
        A 64-character sha256 hex digest, sized to fit ``findings.dedupe_key``.
    """
    value = category.value if isinstance(category, FindingCategory) else str(category)
    bucket = "-" if line is None else str(max(int(line), 1) // 10)
    normalised = _WORD_RE.sub(" ", str(title).lower()).strip()
    payload = "|".join((value, _normalise_path(file_path), bucket, normalised))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ======================================================================================
# Input normalisation
# ======================================================================================


def _normalise_path(path: Any) -> str:
    """Normalise a path to the repository-relative POSIX form the analyzer emits."""
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _pick(obj: Any, names: Sequence[str]) -> Any:
    """Return the first present attribute or mapping key from ``names``."""
    if obj is None:
        return None
    for name in names:
        if isinstance(obj, Mapping):
            if name in obj and obj[name] is not None:
                return obj[name]
            continue
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return None


def _as_int(value: Any, default: int | None = None) -> int | None:
    """Coerce to ``int``, returning ``default`` when impossible."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    """Coerce to ``float``, returning ``default`` when impossible."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _iter_items(container: Any, names: Sequence[str]) -> list[Any]:
    """Return a list of items from ``container``, looking through wrapper attributes.

    Accepts the collection itself, an object/mapping holding it under one of ``names``, or
    a wrapper holding *another* wrapper (``DiffAnalysis.diff.files``). Callables are
    invoked, so the analyzer's ``DependencyGraph.nodes()`` works alongside
    ``GraphResponse.nodes``.
    """
    if container is None:
        return []
    if isinstance(container, (list, tuple, set, frozenset)):
        return list(container)
    candidate = _pick(container, names)
    if callable(candidate):
        try:
            candidate = candidate()
        except Exception:  # noqa: BLE001 - a hostile accessor must not break a rule
            logger.debug("rules.accessor_failed", names=list(names))
            return []
    if candidate is None:
        for wrapper in ("diff", "result", "graph", "analysis"):
            nested = _pick(container, (wrapper,))
            if nested is not None and nested is not container:
                return _iter_items(nested, names)
        return []
    if isinstance(candidate, Mapping):
        return list(candidate.values())
    if isinstance(candidate, (list, tuple, set, frozenset)):
        return list(candidate)
    return [candidate]


def changed_paths(diff: Any) -> set[str]:
    """Extract the set of repository-relative paths a pull request touches.

    Accepts a bare iterable of paths, a ``DiffResult`` / ``DiffAnalysis`` (anything with a
    ``files`` collection of objects carrying ``path``), a mapping of the same, or ``None``.
    Renames contribute **both** names, because a caller that still references the old path
    is exactly the kind of breakage these rules look for.

    Args:
        diff: The diff in whatever shape the caller has.

    Returns:
        Normalised POSIX paths; empty when nothing could be extracted.
    """
    if diff is None:
        return set()
    if isinstance(diff, (set, frozenset)) or (
        isinstance(diff, (list, tuple)) and all(isinstance(item, str) for item in diff)
    ):
        return {_normalise_path(item) for item in diff if str(item).strip()}

    explicit = _pick(diff, ("changed_paths", "paths"))
    if isinstance(explicit, (list, tuple, set, frozenset)):
        return {_normalise_path(item) for item in explicit if str(item).strip()}

    paths: set[str] = set()
    for entry in _iter_items(diff, ("files", "file_diffs", "changed_files")):
        if isinstance(entry, str):
            paths.add(_normalise_path(entry))
            continue
        for key in ("path", "old_path", "new_path", "filename"):
            value = _pick(entry, (key,))
            if value:
                paths.add(_normalise_path(value))
    paths.discard("")
    return paths


def changed_lines(diff: Any) -> dict[str, set[int]]:
    """Extract ``path -> {added line numbers}`` for the head side of a pull request.

    Used by :func:`security_findings_from_tools` to keep only findings that land on lines
    this pull request actually wrote (ADR-0009's line-scope filter). Deletions are not
    included: there is no head-side line to comment on.

    Args:
        diff: The diff in whatever shape the caller has.

    Returns:
        A mapping of normalised path to the set of added line numbers. Empty when the
        diff carries no per-line information.
    """
    result: dict[str, set[int]] = {}
    for entry in _iter_items(diff, ("files", "file_diffs", "changed_files")):
        if isinstance(entry, str):
            continue
        path = _normalise_path(_pick(entry, ("path", "new_path", "filename")) or "")
        if not path:
            continue
        raw = _pick(entry, ("added_lines", "added", "new_lines"))
        if not isinstance(raw, (list, tuple, set, frozenset)):
            continue
        lines = {value for value in (_as_int(item) for item in raw) if value is not None}
        if lines:
            result.setdefault(path, set()).update(lines)
    return result


@dataclass(frozen=True, slots=True)
class ChangedSymbol:
    """One symbol the pull request changed, normalised for the rules.

    Attributes:
        qualified_name: Dotted/slashed name unique inside its file.
        file_path: Repository-relative POSIX path.
        line: 1-based declaration line, or ``None``.
        complexity: Cyclomatic complexity at the head commit.
        complexity_delta: Change in cyclomatic complexity introduced by this PR.
        symbol_type: ``app.models.enums.SymbolType`` value, when known.
        change_type: ``app.models.enums.ChangeType`` value, when known.
        is_test: Whether the symbol is itself test code.
    """

    qualified_name: str
    file_path: str
    line: int | None = None
    complexity: int = 0
    complexity_delta: int = 0
    symbol_type: str = ""
    change_type: str = ""
    is_test: bool = False

    @property
    def display_name(self) -> str:
        """Short, human-facing name (the last dotted/slashed segment)."""
        return _short_name(self.qualified_name)


def normalise_changed_symbols(source: Any) -> list[ChangedSymbol]:
    """Normalise whatever the diff analyser produced into :class:`ChangedSymbol` objects.

    Accepts a list of dataclasses, Pydantic models or dicts, or a container exposing them
    under ``changed_symbols`` / ``symbols``. Entries with no qualified name are dropped.

    Args:
        source: The changed-symbol collection in whatever shape the caller has.

    Returns:
        Normalised changed symbols, in input order.
    """
    out: list[ChangedSymbol] = []
    for entry in _iter_items(source, ("changed_symbols", "symbols", "changed")):
        qualified_name = str(_pick(entry, ("qualified_name", "qname", "name")) or "").strip()
        if not qualified_name:
            continue
        file_path = _normalise_path(_pick(entry, ("file_path", "path", "file")) or "")
        if not file_path and _NODE_ID_SEPARATOR in qualified_name:
            file_path, qualified_name = qualified_name.split(_NODE_ID_SEPARATOR, 1)
            file_path = _normalise_path(file_path)
        complexity = _as_int(
            _pick(
                entry,
                (
                    "cyclomatic_complexity",
                    "complexity",
                    "complexity_after",
                    "max_complexity",
                ),
            ),
            0,
        )
        delta = _as_int(_pick(entry, ("complexity_delta", "delta_complexity")))
        if delta is None:
            before = _as_int(_pick(entry, ("complexity_before", "base_complexity")), 0) or 0
            delta = (complexity or 0) - before if before else 0
        out.append(
            ChangedSymbol(
                qualified_name=qualified_name,
                file_path=file_path,
                line=_as_int(_pick(entry, ("start_line", "line", "lineno"))),
                complexity=complexity or 0,
                complexity_delta=delta,
                symbol_type=str(_pick(entry, ("symbol_type", "type")) or ""),
                change_type=str(_pick(entry, ("change_type", "status")) or ""),
                is_test=bool(_pick(entry, ("is_test",)) or False),
            )
        )
    return out


def _short_name(qualified_name: str) -> str:
    """Last segment of a qualified name (``"a.b.calculate"`` -> ``"calculate"``)."""
    text = str(qualified_name or "")
    for separator in (".", "/", "#", ":"):
        if separator in text:
            text = text.rsplit(separator, 1)[-1]
    return text or str(qualified_name or "")


# ======================================================================================
# Impact-graph view
# ======================================================================================


@dataclass(frozen=True, slots=True)
class GraphNodeView:
    """A dependency-graph node, normalised for the rules."""

    id: str
    qualified_name: str
    file_path: str
    line: int | None = None
    symbol_type: str = ""
    is_test: bool = False

    @property
    def display_name(self) -> str:
        """Short, human-facing name."""
        return _short_name(self.qualified_name)

    @property
    def location(self) -> str:
        """``"path:line"`` when a line is known, else just the path."""
        return f"{self.file_path}:{self.line}" if self.line else self.file_path


@dataclass(frozen=True, slots=True)
class GraphEdgeView:
    """A dependency-graph edge, normalised for the rules. Points dependent -> dependency."""

    source: str
    target: str
    type: str = RelationshipType.USES.value
    confidence: float = 1.0
    line: int | None = None


@dataclass
class ImpactIndex:
    """A read-only index over an impact graph, whatever shape it arrived in.

    Accepts an :class:`~app.schemas.impact.ImpactAnalysisResult`, a
    :class:`~app.schemas.graph.GraphResponse`, the analyzer's ``DependencyGraph``, or the
    plain dict any of those becomes in ``pr_analyses.impact_graph``.

    Edges point from dependent to dependency (normative, see
    ``codelens_analyzer.graph.model``), so a symbol's *callers* are the sources of its
    incoming edges — which is exactly what :meth:`dependents` returns.

    Attributes:
        nodes: Node id -> node.
        cycles: Dependency cycles, each a list of node ids.
    """

    nodes: dict[str, GraphNodeView] = field(default_factory=dict)
    cycles: list[list[str]] = field(default_factory=list)
    _by_name: dict[str, list[GraphNodeView]] = field(default_factory=dict, repr=False)
    _incoming: dict[str, list[GraphEdgeView]] = field(default_factory=dict, repr=False)

    @classmethod
    def from_impact(cls, impact: Any) -> ImpactIndex:
        """Build an index from any supported impact/graph representation.

        Args:
            impact: The impact analysis result, graph response, dependency graph, or dict.

        Returns:
            A populated index; an empty one when ``impact`` is ``None`` or unreadable.
        """
        index = cls()
        if impact is None:
            return index

        graph: Any = impact
        nested = _pick(impact, ("graph",))
        if nested is not None and nested is not impact:
            graph = nested

        for raw in _iter_items(graph, ("nodes",)):
            node = _node_view(raw)
            if node is None:
                continue
            index.nodes[node.id] = node
            index._by_name.setdefault(node.qualified_name, []).append(node)

        for raw in _iter_items(graph, ("edges",)):
            edge = _edge_view(raw)
            if edge is None:
                continue
            index._incoming.setdefault(edge.target, []).append(edge)

        for raw_cycle in _iter_items(graph, ("cycles",)):
            if isinstance(raw_cycle, (list, tuple)):
                cycle = [str(item) for item in raw_cycle if str(item)]
                if cycle:
                    index.cycles.append(cycle)

        # The root of an ImpactAnalysisResult is not necessarily in `graph.nodes`.
        root = _pick(impact, ("root",))
        if root is not None:
            node = _node_view(root)
            if node is not None and node.id not in index.nodes:
                index.nodes[node.id] = node
                index._by_name.setdefault(node.qualified_name, []).append(node)
        return index

    def find(self, qualified_name: str, file_path: str | None = None) -> GraphNodeView | None:
        """Locate a node by qualified name, preferring one in ``file_path``.

        Args:
            qualified_name: The symbol's qualified name, or a full ``path::name`` node id.
            file_path: Preferred declaring file, used to disambiguate a name that several
                files declare.

        Returns:
            The best matching node, or ``None``.
        """
        name = str(qualified_name or "").strip()
        if not name:
            return None
        if name in self.nodes:
            return self.nodes[name]
        if file_path:
            direct = f"{_normalise_path(file_path)}{_NODE_ID_SEPARATOR}{name}"
            if direct in self.nodes:
                return self.nodes[direct]
        if _NODE_ID_SEPARATOR in name:
            path, _, bare = name.partition(_NODE_ID_SEPARATOR)
            return self.find(bare, file_path or path)

        candidates = self._by_name.get(name, [])
        if not candidates:
            short = _short_name(name)
            candidates = [
                node
                for node in self.nodes.values()
                if node.qualified_name == short or node.display_name == short
            ]
        if not candidates:
            return None
        if file_path:
            wanted = _normalise_path(file_path)
            for node in candidates:
                if node.file_path == wanted:
                    return node
        return candidates[0]

    def dependents(
        self,
        node_id: str,
        types: Iterable[str] | None = None,
    ) -> list[tuple[GraphNodeView, GraphEdgeView]]:
        """Return the nodes that depend on ``node_id``, with the edge that proves it.

        Args:
            node_id: The node whose dependents are wanted.
            types: Restrict to these edge types; ``None`` accepts every type.

        Returns:
            ``(dependent_node, edge)`` pairs. Edges whose source is not a known node are
            skipped: a dependent we cannot name is not evidence.
        """
        wanted = frozenset(types) if types is not None else None
        out: list[tuple[GraphNodeView, GraphEdgeView]] = []
        seen: set[str] = set()
        for edge in self._incoming.get(node_id, ()):
            if wanted is not None and edge.type not in wanted:
                continue
            if edge.source in seen:
                continue
            node = self.nodes.get(edge.source)
            if node is None or node.id.startswith(_EXTERNAL_NODE_PREFIX):
                continue
            seen.add(edge.source)
            out.append((node, edge))
        out.sort(key=lambda pair: (pair[0].file_path, pair[0].qualified_name))
        return out

    def locations(self) -> dict[str, tuple[str, int | None]]:
        """Return ``qualified_name -> (file_path, line)`` for every symbol node."""
        out: dict[str, tuple[str, int | None]] = {}
        for node in self.nodes.values():
            if node.file_path and node.qualified_name not in out:
                out[node.qualified_name] = (node.file_path, node.line)
        return out


def _node_view(raw: Any) -> GraphNodeView | None:
    """Normalise one graph node, or return ``None`` when it carries no identity."""
    if raw is None:
        return None
    if isinstance(raw, str):
        identifier = raw
        file_path, _, qualified_name = raw.partition(_NODE_ID_SEPARATOR)
        if not qualified_name:
            qualified_name = raw
            file_path = ""
        return GraphNodeView(
            id=identifier,
            qualified_name=qualified_name,
            file_path=_normalise_path(file_path),
        )
    identifier = str(_pick(raw, ("id", "node_id")) or "")
    qualified_name = str(_pick(raw, ("qualified_name", "qname", "name", "label")) or "")
    file_path = _normalise_path(_pick(raw, ("file_path", "path", "file")) or "")
    if not identifier and file_path and qualified_name:
        identifier = f"{file_path}{_NODE_ID_SEPARATOR}{qualified_name}"
    if not identifier:
        return None
    if not qualified_name:
        if identifier.startswith(_FILE_NODE_PREFIX):
            qualified_name = identifier[len(_FILE_NODE_PREFIX) :]
        elif _NODE_ID_SEPARATOR in identifier:
            qualified_name = identifier.split(_NODE_ID_SEPARATOR, 1)[1]
        else:
            qualified_name = identifier
    if not file_path and _NODE_ID_SEPARATOR in identifier:
        head = identifier.split(_NODE_ID_SEPARATOR, 1)[0]
        file_path = "" if head in ("file", "external") else _normalise_path(head)
    symbol_type = str(_pick(raw, ("symbol_type", "type")) or "")
    return GraphNodeView(
        id=identifier,
        qualified_name=qualified_name,
        file_path=file_path,
        line=_as_int(_pick(raw, ("line", "start_line"))),
        symbol_type=symbol_type,
        is_test=bool(_pick(raw, ("is_test",)) or False),
    )


def _edge_view(raw: Any) -> GraphEdgeView | None:
    """Normalise one graph edge, or return ``None`` when either endpoint is missing."""
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        return GraphEdgeView(source=str(raw[0]), target=str(raw[1]))
    source = str(_pick(raw, ("source", "from", "src")) or "")
    target = str(_pick(raw, ("target", "to", "dst")) or "")
    if not source or not target:
        return None
    edge_type = str(
        _pick(raw, ("type", "relationship_type", "kind")) or RelationshipType.USES.value
    )
    return GraphEdgeView(
        source=source,
        target=target,
        type=edge_type.strip().lower(),
        confidence=min(max(_as_float(_pick(raw, ("confidence",)), 1.0), 0.0), 1.0),
        line=_as_int(_pick(raw, ("line",))),
    )


# ======================================================================================
# Finding construction
# ======================================================================================


def _finding(
    scope: FindingScope,
    *,
    severity: Severity | str,
    confidence: float,
    category: FindingCategory,
    source: FindingSource,
    file_path: str,
    title: str,
    message: str,
    line: int | None = None,
    end_line: int | None = None,
    explanation: str | None = None,
    evidence: Sequence[str] = (),
    suggested_action: str | None = None,
    suggested_tests: Sequence[str] = (),
    rule_id: str | None = None,
) -> FindingCreate:
    """Build one :class:`FindingCreate`, redacting secrets from every free-text field.

    Redaction is applied here rather than at the call sites because rule text quotes real
    source code, tool output and signatures — any of which can contain a token that must
    never be echoed into a GitHub comment or a log line.
    """
    return FindingCreate(
        pr_analysis_id=scope.pr_analysis_id,
        pull_request_id=scope.pull_request_id,
        repository_id=scope.repository_id,
        file_path=_normalise_path(file_path),
        line=line,
        end_line=end_line,
        severity=coerce_severity(severity),
        confidence=min(max(float(confidence), 0.0), 1.0),
        category=category,
        source=source,
        title=redact_secrets(title)[:300],
        message=redact_secrets(message),
        explanation=redact_secrets(explanation) if explanation else None,
        evidence=[redact_secrets(str(item)) for item in list(evidence)[:MAX_EVIDENCE]],
        suggested_action=redact_secrets(suggested_action) if suggested_action else None,
        suggested_tests=[redact_secrets(str(item)) for item in suggested_tests],
        rule_id=rule_id[:128] if rule_id else None,
        dedupe_key=dedupe_key(category, file_path, line, title),
    )


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    """Render ``count`` with the right noun form."""
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _signature_of(change: Any, key: str) -> str:
    """Read one side of a signature change, falling back to a readable placeholder."""
    value = _pick(change, (key,))
    text = str(value).strip() if value is not None else ""
    return text or "(unknown)"


# ======================================================================================
# Rule: breaking signature change with un-updated callers
# ======================================================================================


def breaking_change_findings(
    signals: AnalysisSignals,
    impact: Any = None,
    diff: Any = None,
    *,
    scope: FindingScope,
    index: ImpactIndex | None = None,
) -> list[FindingCreate]:
    """Report breaking signature changes whose callers this pull request did not update.

    **This is the rule the product is built around.** For each breaking
    ``SignatureChange`` it resolves the symbol's callers from the dependency graph, checks
    which of those caller files the pull request also modifies, and reports the ones it did
    not:

        ``calculateDraft() changed its signature. CodeLens found 4 callers; 3 were
        updated, but FinalizeVoyage() still uses the old signature.``

    Confidence is :data:`_CONF_BREAKING_RESOLVED` (0.95) when every stale caller was
    reached over a fully-resolved graph edge, and is scaled down by the *minimum* edge
    confidence otherwise — one shaky import resolution should temper the whole claim, not
    be averaged away by nine solid ones. When the graph resolves no callers at all but the
    signals still report some, the finding is emitted at
    :data:`_CONF_BREAKING_UNRESOLVED` (0.60), below the default publish gate: it reaches
    the dashboard, not the pull request.

    Args:
        signals: The evidence bundle; ``signature_changes`` drives this rule.
        impact: The impact analysis / dependency graph used to resolve callers.
        diff: The pull request diff, used to decide which callers were updated.
        scope: The ids to stamp on each finding.
        index: A prebuilt :class:`ImpactIndex`, to avoid re-indexing per rule.

    Returns:
        HIGH findings, at most :data:`MAX_FINDINGS_PER_RULE`.
    """
    graph = index if index is not None else ImpactIndex.from_impact(impact)
    touched = changed_paths(diff)
    findings: list[FindingCreate] = []

    for change in _iter_items(signals, ("signature_changes",)):
        if not bool(_pick(change, ("is_breaking",))):
            continue
        qualified_name = str(_pick(change, ("qualified_name", "name")) or "").strip()
        if not qualified_name:
            continue
        declared_in = _normalise_path(_pick(change, ("file_path", "path")) or "")
        node = graph.find(qualified_name, declared_in or None)
        file_path = node.file_path if node is not None else declared_in
        line = node.line if node is not None else _as_int(_pick(change, ("line", "start_line")))
        short = _short_name(qualified_name)
        old_signature = _signature_of(change, "old_signature")
        new_signature = _signature_of(change, "new_signature")

        callers = graph.dependents(node.id, CALLER_EDGE_TYPES) if node is not None else []
        updated = [pair for pair in callers if pair[0].file_path in touched]
        stale = [pair for pair in callers if pair[0].file_path not in touched]

        base_evidence = [
            f"{file_path or '(unknown file)'}:{line or '?'} - signature changed: "
            f"{old_signature} -> {new_signature}"
        ]
        parameter_notes = _parameter_notes(change)
        if parameter_notes:
            base_evidence.append(parameter_notes)

        if callers and not stale:
            # Every caller sits in a file this PR also modifies: nothing to warn about.
            continue

        if callers:
            finding = _breaking_with_callers(
                scope,
                short=short,
                qualified_name=qualified_name,
                file_path=file_path,
                line=line,
                callers=callers,
                updated=updated,
                stale=stale,
                old_signature=old_signature,
                new_signature=new_signature,
                base_evidence=base_evidence,
            )
        else:
            reported = _as_int(_pick(change, ("caller_count",)), 0) or 0
            if reported <= 0:
                continue
            finding = _breaking_without_callers(
                scope,
                short=short,
                file_path=file_path,
                line=line,
                reported=reported,
                old_signature=old_signature,
                new_signature=new_signature,
                base_evidence=base_evidence,
            )
        findings.append(finding)
        if len(findings) >= MAX_FINDINGS_PER_RULE:
            break

    return findings


def _parameter_notes(change: Any) -> str:
    """Summarise added/removed parameters and return-type churn, when reported."""
    added = [str(item) for item in (_pick(change, ("added_parameters",)) or []) if str(item)]
    removed = [str(item) for item in (_pick(change, ("removed_parameters",)) or []) if str(item)]
    notes: list[str] = []
    if added:
        notes.append(f"added parameter(s): {', '.join(added)}")
    if removed:
        notes.append(f"removed parameter(s): {', '.join(removed)}")
    if bool(_pick(change, ("return_type_changed",))):
        notes.append("return type changed")
    return "; ".join(notes)


def _breaking_with_callers(
    scope: FindingScope,
    *,
    short: str,
    qualified_name: str,
    file_path: str,
    line: int | None,
    callers: Sequence[tuple[GraphNodeView, GraphEdgeView]],
    updated: Sequence[tuple[GraphNodeView, GraphEdgeView]],
    stale: Sequence[tuple[GraphNodeView, GraphEdgeView]],
    old_signature: str,
    new_signature: str,
    base_evidence: Sequence[str],
) -> FindingCreate:
    """Build the HIGH finding for a breaking change with named, un-updated callers."""
    min_confidence = min((edge.confidence for _node, edge in stale), default=1.0)
    confidence = _CONF_BREAKING_RESOLVED * min(min_confidence, 1.0)

    stale_names = [node.display_name for node, _edge in stale]
    listed = ", ".join(f"{name}()" for name in stale_names[:3])
    if len(stale_names) > 3:
        listed += f" and {len(stale_names) - 3} more"
    verb = "still uses" if len(stale_names) == 1 else "still use"

    message = (
        f"{short}() changed its signature. CodeLens found "
        f"{_plural(len(callers), 'caller')}; {len(updated)} were updated, but "
        f"{listed} {verb} the old signature."
    )
    explanation = (
        f"The declaration moved from `{old_signature}` to `{new_signature}`. "
        f"Callers come from the resolved dependency graph, not from a text search, so "
        f'each one below is a real reference. "Updated" means the caller\'s file is also '
        f"modified by this pull request; the callers listed as stale are in files this "
        f"pull request does not touch, so they will still pass the old arguments at "
        f"runtime."
    )
    evidence = list(base_evidence)
    for node, edge in list(stale)[: MAX_EVIDENCE - len(base_evidence)]:
        location = f"{node.file_path}:{edge.line}" if edge.line else node.location
        evidence.append(
            f"{location} - {node.qualified_name} {edge.type} {qualified_name} "
            f"(edge confidence {edge.confidence:.2f}, not modified by this PR)"
        )

    return _finding(
        scope,
        severity=Severity.HIGH,
        confidence=confidence,
        category=FindingCategory.BREAKING_CHANGE,
        source=FindingSource.GRAPH_ANALYSIS,
        file_path=file_path,
        line=line,
        title=f"Breaking signature change to {short}() with {len(stale)} un-updated caller(s)",
        message=message,
        explanation=explanation,
        evidence=evidence,
        suggested_action=(
            f"Update {listed} to the new signature `{new_signature}`, or keep "
            f"backwards compatibility by giving the new parameters defaults."
        ),
        suggested_tests=[
            f"A test that calls {node.qualified_name} and asserts it still works after the "
            f"{short}() signature change"
            for node, _edge in list(stale)[:3]
        ],
        rule_id="codelens.breaking-signature-change",
    )


def _breaking_without_callers(
    scope: FindingScope,
    *,
    short: str,
    file_path: str,
    line: int | None,
    reported: int,
    old_signature: str,
    new_signature: str,
    base_evidence: Sequence[str],
) -> FindingCreate:
    """Build the reduced-confidence finding used when callers could not be resolved."""
    return _finding(
        scope,
        severity=Severity.HIGH,
        confidence=_CONF_BREAKING_UNRESOLVED,
        category=FindingCategory.BREAKING_CHANGE,
        source=FindingSource.GRAPH_ANALYSIS,
        file_path=file_path,
        line=line,
        title=f"Breaking signature change to {short}()",
        message=(
            f"{short}() changed its signature and {_plural(reported, 'caller')} were "
            f"reported, but CodeLens could not resolve them in the dependency graph, so it "
            f"cannot say whether they were updated."
        ),
        explanation=(
            f"The declaration moved from `{old_signature}` to `{new_signature}`. The "
            f"callers are unresolved - most often because the repository index predates "
            f"this branch, or because the call is dynamic. Confidence is deliberately "
            f"held below the publish threshold so this reaches the dashboard rather than "
            f"the pull request."
        ),
        evidence=[
            *base_evidence,
            f"{reported} caller(s) reported by diff analysis, 0 resolved in the graph",
        ],
        suggested_action=(
            "Re-index the repository so callers can be resolved, then re-run the analysis."
        ),
        rule_id="codelens.breaking-signature-change-unresolved",
    )


# ======================================================================================
# Rule: deleted exported symbol with live dependents
# ======================================================================================


def deleted_symbol_findings(
    signals: AnalysisSignals,
    impact: Any = None,
    diff: Any = None,
    *,
    scope: FindingScope,
    index: ImpactIndex | None = None,
) -> list[FindingCreate]:
    """Report exported symbols this pull request removes while dependents remain.

    A deletion is the most complete kind of breaking change: there is no signature left
    to adapt to. The rule only fires when at least one dependent lives in a file the pull
    request does **not** touch, because a symbol deleted together with everything that
    used it is a clean refactor.

    Args:
        signals: The evidence bundle; ``deleted_public_symbols`` drives this rule.
        impact: The impact analysis / dependency graph used to resolve dependents.
        diff: The pull request diff, used to spot dependents removed in the same PR.
        scope: The ids to stamp on each finding.
        index: A prebuilt :class:`ImpactIndex`, to avoid re-indexing per rule.

    Returns:
        HIGH findings, at most :data:`MAX_FINDINGS_PER_RULE`.
    """
    graph = index if index is not None else ImpactIndex.from_impact(impact)
    touched = changed_paths(diff)
    findings: list[FindingCreate] = []

    for raw_name in _pick(signals, ("deleted_public_symbols",)) or []:
        qualified_name = str(raw_name or "").strip()
        if not qualified_name:
            continue
        node = graph.find(qualified_name)
        if node is None:
            continue
        dependents = graph.dependents(node.id)
        stale = [pair for pair in dependents if pair[0].file_path not in touched]
        if not stale:
            continue

        min_confidence = min(edge.confidence for _node, edge in stale)
        names = [node_.display_name for node_, _edge in stale]
        listed = ", ".join(f"{name}()" for name in names[:3])
        if len(names) > 3:
            listed += f" and {len(names) - 3} more"
        short = node.display_name

        evidence = [
            f"{node.location} - exported {node.symbol_type or 'symbol'} "
            f"{node.qualified_name} removed by this pull request"
        ]
        for dependent, edge in stale[: MAX_EVIDENCE - 1]:
            location = f"{dependent.file_path}:{edge.line}" if edge.line else dependent.location
            evidence.append(
                f"{location} - {dependent.qualified_name} {edge.type} {node.qualified_name} "
                f"(edge confidence {edge.confidence:.2f}, not modified by this PR)"
            )

        findings.append(
            _finding(
                scope,
                severity=Severity.HIGH,
                confidence=_CONF_DELETED_SYMBOL * min(min_confidence, 1.0),
                category=FindingCategory.BREAKING_CHANGE,
                source=FindingSource.GRAPH_ANALYSIS,
                file_path=node.file_path,
                line=node.line,
                title=f"Exported symbol {short} deleted with {len(stale)} live dependent(s)",
                message=(
                    f"{short} is exported and removed by this pull request, but "
                    f"{listed} {'still depends' if len(names) == 1 else 'still depend'} on "
                    f"it in files this pull request does not change."
                ),
                explanation=(
                    "Dependents come from the resolved dependency graph, so each one is a "
                    "real reference rather than a name match. Removing the symbol leaves "
                    "them referring to something that no longer exists."
                ),
                evidence=evidence,
                suggested_action=(
                    f"Either keep {short} as a deprecated re-export, or update {listed} in "
                    f"this pull request."
                ),
                rule_id="codelens.deleted-exported-symbol",
            )
        )
        if len(findings) >= MAX_FINDINGS_PER_RULE:
            break

    return findings


# ======================================================================================
# Rule: changed code with no test
# ======================================================================================


def missing_test_findings(
    signals: AnalysisSignals,
    test_analysis: Any = None,
    *,
    scope: FindingScope,
    index: ImpactIndex | None = None,
    locations: Mapping[str, tuple[str, int | None]] | None = None,
) -> list[FindingCreate]:
    """Report changed, non-trivial symbols that have no associated test.

    Severity is MEDIUM at confidence :data:`_CONF_MISSING_TEST` (0.85) when the pull
    request touched no test file at all. When it *did* change tests but still left some
    changed symbols uncovered, the finding drops to LOW: the author is clearly writing
    tests, and nagging them about coverage they consciously scoped is exactly the noise
    ADR-0009 exists to prevent.

    Args:
        signals: The evidence bundle; ``missing_test_symbols`` drives this rule.
        test_analysis: Optional richer output from
            ``app.services.analysis.test_analysis`` — consulted only to locate symbols.
        scope: The ids to stamp on each finding.
        index: A prebuilt :class:`ImpactIndex`, used to resolve a symbol's file and line.
        locations: Explicit ``qualified_name -> (file_path, line)`` overrides.

    Returns:
        MEDIUM/LOW findings, at most :data:`MAX_FINDINGS_PER_RULE`.
    """
    missing = [str(name).strip() for name in (_pick(signals, ("missing_test_symbols",)) or [])]
    missing = [name for name in missing if name]
    if not missing:
        return []

    resolved: dict[str, tuple[str, int | None]] = {}
    if index is not None:
        resolved.update(index.locations())
    for entry in _iter_items(test_analysis, ("missing_tests", "untested_symbols", "uncovered")):
        name = str(_pick(entry, ("qualified_name", "qname", "name")) or "").strip()
        path = _normalise_path(_pick(entry, ("file_path", "path", "file")) or "")
        if name and path:
            resolved[name] = (path, _as_int(_pick(entry, ("start_line", "line"))))
    if locations:
        resolved.update({str(k): v for k, v in locations.items()})

    tests_changed = _as_int(_pick(signals, ("tests_changed",)), 0) or 0
    coverage_ratio = _as_float(_pick(signals, ("test_coverage_ratio",)), 0.0)
    severity = Severity.LOW if tests_changed > 0 else Severity.MEDIUM

    findings: list[FindingCreate] = []
    for qualified_name in missing:
        file_path, line = _resolve_location(qualified_name, resolved)
        if not file_path:
            logger.debug("rules.missing_test.unlocatable_symbol", symbol=qualified_name)
            continue
        short = _short_name(qualified_name)
        findings.append(
            _finding(
                scope,
                severity=severity,
                confidence=_CONF_MISSING_TEST,
                category=FindingCategory.MISSING_TEST,
                source=FindingSource.TEST_ANALYSIS,
                file_path=file_path,
                line=line,
                title=f"{short} changed with no test covering it",
                message=(
                    f"{short} is changed by this pull request and no test in the "
                    f"repository references it"
                    + (
                        f". The pull request does change {_plural(tests_changed, 'test')}, "
                        f"but none of them reach this symbol."
                        if tests_changed
                        else ", and this pull request changes no test files."
                    )
                ),
                explanation=(
                    f"The link between tests and code comes from the dependency graph's "
                    f"`tests` edges, so this means no test file imports or calls "
                    f"{qualified_name} - not merely that its name does not appear in a "
                    f"test. Measured coverage of the changed code is "
                    f"{coverage_ratio * 100:.0f}%."
                ),
                evidence=[
                    f"{file_path}:{line or '?'} - {qualified_name} changed with no incoming "
                    f"`tests` edge",
                    f"{_plural(tests_changed, 'test')} changed in this pull request",
                    f"changed-code test coverage ratio: {coverage_ratio:.2f}",
                ],
                suggested_action=(
                    f"Add a test that exercises {short} directly, covering both the "
                    f"behaviour it had before and the behaviour this pull request gives it."
                ),
                suggested_tests=[
                    f"test_{_snake(short)}_happy_path",
                    f"test_{_snake(short)}_handles_invalid_input",
                ],
                rule_id="codelens.missing-test",
            )
        )
        if len(findings) >= MAX_FINDINGS_PER_RULE:
            break

    return findings


def _resolve_location(
    qualified_name: str,
    resolved: Mapping[str, tuple[str, int | None]],
) -> tuple[str, int | None]:
    """Best-effort ``(file_path, line)`` for a qualified name."""
    if qualified_name in resolved:
        return resolved[qualified_name]
    if _NODE_ID_SEPARATOR in qualified_name:
        path, _, name = qualified_name.partition(_NODE_ID_SEPARATOR)
        if name in resolved:
            return resolved[name]
        return _normalise_path(path), None
    short = _short_name(qualified_name)
    if short in resolved:
        return resolved[short]
    return "", None


def _snake(name: str) -> str:
    """Convert an identifier to a lower_snake_case fragment usable in a test name."""
    spaced = re.sub(r"(?<!^)(?=[A-Z])", "_", str(name))
    return _WORD_RE.sub("_", spaced.lower()).strip("_") or "symbol"


# ======================================================================================
# Rule: complexity threshold / spike
# ======================================================================================


def complexity_findings(
    changed_symbols: Any,
    *,
    scope: FindingScope,
) -> list[FindingCreate]:
    """Report changed symbols that are too complex, or that this PR made much worse.

    Two independent triggers: an absolute cyclomatic complexity above
    :data:`COMPLEXITY_THRESHOLD`, or an increase of more than
    :data:`COMPLEXITY_DELTA_THRESHOLD` in this pull request. The second matters on its
    own — a function going from 8 to 14 branches is a trend worth naming even though it
    never crosses the absolute bar.

    Confidence is :data:`_CONF_COMPLEXITY` (0.90) because this is a measurement taken from
    the parse tree, not an inference.

    Args:
        changed_symbols: The changed symbols, in any shape
            :func:`normalise_changed_symbols` accepts.
        scope: The ids to stamp on each finding.

    Returns:
        HIGH/MEDIUM findings, worst first, at most :data:`MAX_FINDINGS_PER_RULE`.
    """
    symbols = [
        symbol
        for symbol in normalise_changed_symbols(changed_symbols)
        if not symbol.is_test
        and (
            symbol.complexity > COMPLEXITY_THRESHOLD
            or symbol.complexity_delta > COMPLEXITY_DELTA_THRESHOLD
        )
    ]
    symbols.sort(key=lambda item: (item.complexity, item.complexity_delta), reverse=True)

    findings: list[FindingCreate] = []
    for symbol in symbols[:MAX_FINDINGS_PER_RULE]:
        if not symbol.file_path:
            continue
        crossed = symbol.complexity > COMPLEXITY_THRESHOLD
        spiked = symbol.complexity_delta > COMPLEXITY_DELTA_THRESHOLD
        severe = symbol.complexity > COMPLEXITY_THRESHOLD * 2 or symbol.complexity_delta > 15
        short = symbol.display_name

        if crossed and spiked:
            message = (
                f"{short} now has a cyclomatic complexity of {symbol.complexity} "
                f"(threshold {COMPLEXITY_THRESHOLD}); this pull request added "
                f"{symbol.complexity_delta} branches to it."
            )
        elif crossed:
            message = (
                f"{short} has a cyclomatic complexity of {symbol.complexity}, above the "
                f"threshold of {COMPLEXITY_THRESHOLD}."
            )
        else:
            message = (
                f"This pull request raised {short}'s cyclomatic complexity by "
                f"{symbol.complexity_delta}, to {symbol.complexity}."
            )

        findings.append(
            _finding(
                scope,
                severity=Severity.HIGH if severe else Severity.MEDIUM,
                confidence=_CONF_COMPLEXITY,
                category=FindingCategory.COMPLEXITY,
                source=FindingSource.RISK_ENGINE,
                file_path=symbol.file_path,
                line=symbol.line,
                title=f"{short} is hard to test (complexity {symbol.complexity})",
                message=message,
                explanation=(
                    f"Cyclomatic complexity counts the independent paths through a "
                    f"function, which is the lower bound on how many test cases it needs "
                    f"for branch coverage - {symbol.complexity} here. Complexity is "
                    f"measured from the parse tree, so the number is exact rather than "
                    f"estimated."
                ),
                evidence=[
                    f"{symbol.file_path}:{symbol.line or '?'} - {symbol.qualified_name} "
                    f"cyclomatic complexity {symbol.complexity} "
                    f"(delta {symbol.complexity_delta:+d} in this pull request)",
                    f"threshold: complexity > {COMPLEXITY_THRESHOLD} or delta > "
                    f"{COMPLEXITY_DELTA_THRESHOLD}",
                ],
                suggested_action=(
                    f"Extract the independent branches of {short} into named helpers so "
                    f"each one can be tested on its own."
                ),
                rule_id="codelens.high-complexity",
            )
        )

    return findings


# ======================================================================================
# Rule: dependency cycles
# ======================================================================================


def cycle_findings(
    cycles: Any,
    diff: Any = None,
    *,
    scope: FindingScope,
    baseline_cycles: Any = None,
) -> list[FindingCreate]:
    """Report dependency cycles this pull request introduces or extends.

    A cycle that already existed and is merely touched is reported at LOW severity — it is
    context, not news. A cycle absent from ``baseline_cycles`` is *introduced* by this pull
    request and is reported at MEDIUM: that is the moment it is cheap to fix. Without a
    baseline the rule cannot tell the two apart and reports conservatively at LOW.

    Args:
        cycles: Cycles at the head commit — a list of node-id lists (or anything
            exposing one under ``cycles``).
        diff: The pull request diff, used to keep only cycles it touches.
        scope: The ids to stamp on each finding.
        baseline_cycles: Cycles at the base commit, used to detect newly introduced ones.

    Returns:
        MEDIUM/LOW findings, at most :data:`MAX_FINDINGS_PER_RULE`.
    """
    touched = changed_paths(diff)
    head = _cycle_list(cycles)
    if not head:
        return []
    base_keys = {_cycle_key(cycle) for cycle in _cycle_list(baseline_cycles)}
    has_baseline = baseline_cycles is not None

    findings: list[FindingCreate] = []
    for cycle in head:
        files = _cycle_files(cycle)
        involved = sorted(files & touched) if touched else []
        if touched and not involved:
            continue
        is_new = has_baseline and _cycle_key(cycle) not in base_keys
        anchor = involved[0] if involved else next(iter(sorted(files)), "")
        if not anchor:
            continue
        chain = " -> ".join(_short_name(item) for item in cycle[:6])
        if len(cycle) > 6:
            chain += " -> ..."

        findings.append(
            _finding(
                scope,
                severity=Severity.MEDIUM if is_new else Severity.LOW,
                confidence=_CONF_CYCLE_NEW if is_new else _CONF_CYCLE_EXISTING,
                category=FindingCategory.ARCHITECTURE,
                source=FindingSource.GRAPH_ANALYSIS,
                file_path=anchor,
                title=(
                    f"{'New' if is_new else 'Existing'} dependency cycle through "
                    f"{_short_name(anchor)}"
                ),
                message=(
                    f"This pull request {'introduces' if is_new else 'touches'} a "
                    f"dependency cycle of {_plural(len(cycle), 'node')}: {chain}."
                ),
                explanation=(
                    "A cycle means neither participant can be understood, tested or "
                    "released without the other. The cycle comes from the resolved "
                    "dependency graph, so every hop is a real import or call."
                    + (
                        ""
                        if has_baseline
                        else " No base-commit graph was available, so CodeLens cannot say "
                        "whether this pull request created the cycle."
                    )
                ),
                evidence=[f"cycle: {' -> '.join(cycle[:MAX_EVIDENCE])}"]
                + [f"{path} - changed by this pull request" for path in involved[:3]],
                suggested_action=(
                    "Break the cycle by moving the shared abstraction into a module both "
                    "sides can depend on, or by inverting one of the dependencies."
                ),
                rule_id="codelens.dependency-cycle",
            )
        )
        if len(findings) >= MAX_FINDINGS_PER_RULE:
            break

    return findings


def _cycle_list(cycles: Any) -> list[list[str]]:
    """Normalise a cycle collection into a list of node-id lists."""
    out: list[list[str]] = []
    for raw in _iter_items(cycles, ("cycles",)):
        if isinstance(raw, str):
            continue
        if isinstance(raw, (list, tuple)):
            cycle = [str(item) for item in raw if str(item)]
            if len(cycle) >= 2:
                out.append(cycle)
    return out


def _cycle_key(cycle: Sequence[str]) -> frozenset[str]:
    """Rotation-independent identity of a cycle."""
    return frozenset(cycle)


def _cycle_files(cycle: Sequence[str]) -> set[str]:
    """Repository files participating in a cycle, derived from its node ids."""
    files: set[str] = set()
    for node in cycle:
        text = str(node)
        if text.startswith(_FILE_NODE_PREFIX):
            files.add(_normalise_path(text[len(_FILE_NODE_PREFIX) :]))
        elif text.startswith(_EXTERNAL_NODE_PREFIX):
            continue
        elif _NODE_ID_SEPARATOR in text:
            files.add(_normalise_path(text.split(_NODE_ID_SEPARATOR, 1)[0]))
    files.discard("")
    return files


# ======================================================================================
# Rule: hotspot files
# ======================================================================================


def hotspot_findings(
    hotspots: Any,
    diff: Any = None,
    *,
    scope: FindingScope,
) -> list[FindingCreate]:
    """Report changed files sitting in the repository's top decile of hotspot score.

    A hotspot is where complexity and change frequency collide: historically the files
    where defects concentrate. Findings are LOW by default (below the publish gate, so
    they inform the dashboard and the summary rather than adding inline comments) and rise
    to MEDIUM for a file in the very worst band.

    Args:
        hotspots: Repository-wide hotspot scores — ``{path: score}`` or a collection of
            objects carrying ``path`` and ``score``. The whole distribution is needed to
            take a percentile; :data:`HOTSPOT_ABSOLUTE_FLOOR` is used when only a handful
            of entries are supplied.
        diff: The pull request diff, used to keep only changed files.
        scope: The ids to stamp on each finding.

    Returns:
        MEDIUM/LOW findings, worst first, at most :data:`MAX_FINDINGS_PER_RULE`.
    """
    scores = _hotspot_scores(hotspots)
    if not scores:
        return []
    touched = changed_paths(diff)
    ranked = sorted(scores.values(), reverse=True)
    if len(ranked) >= _MIN_DISTRIBUTION:
        # How many files the top decile holds, then the score of the last of them. `round`
        # rather than `int` because `1.0 - 0.90` is 0.09999999999999998 in binary floating
        # point, and truncating that would silently drop the tenth file of a hundred.
        top_count = max(1, round(len(ranked) * (1.0 - HOTSPOT_PERCENTILE)))
        cutoff = ranked[min(top_count, len(ranked)) - 1]
    else:
        cutoff = HOTSPOT_ABSOLUTE_FLOOR

    candidates = [
        (path, score)
        for path, score in scores.items()
        if score >= cutoff and score > 0.0 and (not touched or path in touched)
    ]
    candidates.sort(key=lambda item: item[1], reverse=True)

    findings: list[FindingCreate] = []
    for path, score in candidates[:MAX_FINDINGS_PER_RULE]:
        rank = ranked.index(score) + 1 if score in ranked else 0
        percentile = 100.0 * (1.0 - (rank / len(ranked))) if rank and ranked else 0.0
        findings.append(
            _finding(
                scope,
                severity=Severity.MEDIUM if score >= 75.0 else Severity.LOW,
                confidence=_CONF_HOTSPOT,
                category=FindingCategory.COMPLEXITY,
                source=FindingSource.RISK_ENGINE,
                file_path=path,
                title=f"{_short_name(path)} is a change hotspot (score {score:.0f}/100)",
                message=(
                    f"This pull request changes {path}, which scores {score:.0f}/100 on "
                    f"the hotspot ranking - the top {100 - HOTSPOT_PERCENTILE * 100:.0f}% "
                    f"of the repository (rank {rank} of {len(ranked)})."
                ),
                explanation=(
                    "The hotspot score combines cyclomatic complexity, recent churn, "
                    "graph centrality and historical defect fixes. Files that are both "
                    "complex and frequently changed are where defects concentrate, so a "
                    "change here deserves a closer review than its size suggests."
                ),
                evidence=[
                    f"{path} - hotspot score {score:.1f}/100 "
                    f"(rank {rank} of {len(ranked)} files, ~{percentile:.0f}th percentile)",
                    f"top-decile cutoff for this repository: {cutoff:.1f}",
                ],
                suggested_action=(
                    "Review this change more carefully than its size suggests, and "
                    "consider splitting the file if it keeps attracting changes."
                ),
                rule_id="codelens.hotspot-file",
            )
        )
    return findings


def _hotspot_scores(hotspots: Any) -> dict[str, float]:
    """Normalise a hotspot collection into ``{path: score}``."""
    if hotspots is None:
        return {}
    if isinstance(hotspots, Mapping):
        out: dict[str, float] = {}
        for key, value in hotspots.items():
            path = _normalise_path(key)
            if not path:
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[path] = float(value)
            else:
                out[path] = _as_float(_pick(value, ("score", "hotspot_score", "value")), 0.0)
        return out

    out = {}
    for entry in _iter_items(hotspots, ("hotspots", "files", "items")):
        path = _normalise_path(_pick(entry, ("path", "file_path", "file")) or "")
        if not path:
            continue
        out[path] = _as_float(_pick(entry, ("score", "hotspot_score", "value")), 0.0)
    return out


# ======================================================================================
# Rule: security findings from the static-analysis tools
# ======================================================================================


def security_findings_from_tools(
    tool_findings: Any,
    diff: Any = None,
    *,
    scope: FindingScope,
) -> list[FindingCreate]:
    """Normalise Semgrep / dependency-audit output, keeping only what this PR touched.

    Tool output is the noisiest input CodeLens has, so it is filtered hard:

    * only security-relevant categories survive (``security``, ``vulnerable_dependency``);
    * a line-level finding must land within :data:`LINE_CONTEXT` lines of a line this pull
      request added — pre-existing issues belong in the summary, not as inline comments
      (ADR-0009);
    * a file-level finding (an advisory against a lockfile, which has no meaningful line)
      must be in a file this pull request changed.

    Confidence reflects the tool: a dependency-audit advisory is a database lookup
    (:data:`_CONF_TOOL_AUDIT`), a Semgrep pattern match is a strong heuristic
    (:data:`_CONF_TOOL_SEMGREP`).

    Args:
        tool_findings: ``codelens_analyzer.static_analysis.base.ToolFinding`` objects, or
            dicts with the same keys.
        diff: The pull request diff, used for both filters.
        scope: The ids to stamp on each finding.

    Returns:
        Findings inheriting each tool's severity, at most :data:`MAX_FINDINGS_PER_RULE`.
    """
    added = changed_lines(diff)
    touched = changed_paths(diff)
    findings: list[FindingCreate] = []
    skipped_off_diff = 0

    for entry in _iter_items(tool_findings, ("findings", "tool_findings", "items")):
        category = str(_pick(entry, ("category",)) or "").strip().lower()
        if category not in _SECURITY_CATEGORIES:
            continue
        path = _normalise_path(_pick(entry, ("path", "file_path", "file")) or "")
        if not path:
            continue
        line = _as_int(_pick(entry, ("line", "start_line")))
        if not _on_the_diff(path, line, added, touched):
            skipped_off_diff += 1
            continue

        tool = str(_pick(entry, ("tool",)) or "unknown").strip().lower()
        rule = str(_pick(entry, ("rule_id", "rule")) or "").strip()
        severity = str(_pick(entry, ("severity",)) or Severity.MEDIUM.value)
        message = str(_pick(entry, ("message",)) or "").strip() or f"{tool} reported {rule}"
        url = _pick(entry, ("url",))
        confidence = (
            _CONF_TOOL_AUDIT
            if tool in _AUDIT_TOOLS
            else _CONF_TOOL_SEMGREP
            if tool == "semgrep"
            else _CONF_TOOL_OTHER
        )
        is_dependency = category == FindingCategory.VULNERABLE_DEPENDENCY.value

        evidence = [f"{path}:{line or '?'} - {tool} {rule or '(no rule id)'}: {message}"]
        if url:
            evidence.append(f"advisory: {url}")

        findings.append(
            _finding(
                scope,
                severity=severity,
                confidence=confidence,
                category=(
                    FindingCategory.VULNERABLE_DEPENDENCY
                    if is_dependency
                    else FindingCategory.SECURITY
                ),
                source=FindingSource.STATIC_ANALYSIS,
                file_path=path,
                line=line,
                end_line=_as_int(_pick(entry, ("end_line",))),
                title=(
                    f"{'Vulnerable dependency' if is_dependency else 'Security issue'}: "
                    f"{rule or tool}"
                ),
                message=message,
                explanation=(
                    f"Reported by {tool}"
                    + (f" (rule {rule})" if rule else "")
                    + ". Kept because it lands on a line this pull request "
                    + ("changed" if line else "touches")
                    + "; findings elsewhere in the file are reported in the summary only."
                ),
                evidence=evidence,
                suggested_action=(
                    "Upgrade the dependency to a patched version."
                    if is_dependency
                    else f"Address the {tool} finding, or suppress it with a documented reason."
                ),
                rule_id=f"{tool}:{rule}" if rule else tool,
            )
        )
        if len(findings) >= MAX_FINDINGS_PER_RULE:
            break

    if skipped_off_diff:
        logger.debug("rules.security.off_diff_skipped", count=skipped_off_diff)
    return findings


def _on_the_diff(
    path: str,
    line: int | None,
    added: Mapping[str, set[int]],
    touched: set[str],
) -> bool:
    """Whether a tool finding lands on something this pull request changed.

    With no diff information at all every finding is kept: filtering on absent evidence
    would silently drop real issues. That is safe because ADR-0009's publish-time
    line-scope filter runs again with the authoritative diff.
    """
    if not added and not touched:
        return True
    if line is None:
        return not touched or path in touched
    lines = added.get(path)
    if lines is None:
        return not added and path in touched
    return any(abs(line - candidate) <= LINE_CONTEXT for candidate in lines)


# ======================================================================================
# Composition
# ======================================================================================


def run_all_rules(
    scope: FindingScope,
    *,
    signals: AnalysisSignals,
    impact: Any = None,
    diff: Any = None,
    test_analysis: Any = None,
    changed_symbols: Any = None,
    cycles: Any = None,
    baseline_cycles: Any = None,
    hotspots: Any = None,
    tool_findings: Any = None,
    symbol_locations: Mapping[str, tuple[str, int | None]] | None = None,
) -> list[FindingCreate]:
    """Run every deterministic rule and return the combined, de-duplicated findings.

    Each rule is invoked inside its own guard: an exception is logged with the rule's name
    and costs only that rule's findings. A pull-request analysis that produces six of seven
    rule sets is a good analysis; one that produces none because a cycle list was malformed
    is a bug report from a user.

    Findings are de-duplicated on ``dedupe_key`` (first writer wins, and the rules are
    ordered most-authoritative first) and returned sorted by severity then confidence, so
    the publisher's cap keeps the most important ones.

    Args:
        scope: The ids to stamp on every finding.
        signals: The deterministic evidence bundle.
        impact: Impact analysis / dependency graph for the changed symbols.
        diff: The pull request diff.
        test_analysis: Output of ``app.services.analysis.test_analysis``.
        changed_symbols: The changed symbols with their complexity metrics.
        cycles: Dependency cycles at the head commit.
        baseline_cycles: Dependency cycles at the base commit, for new-cycle detection.
        hotspots: Repository-wide hotspot scores.
        tool_findings: Static-analysis tool findings.
        symbol_locations: Explicit ``qualified_name -> (file_path, line)`` overrides.

    Returns:
        The findings, highest severity and confidence first.
    """
    index = ImpactIndex.from_impact(impact)
    rules: tuple[tuple[str, Callable[[], list[FindingCreate]]], ...] = (
        (
            "breaking_change",
            lambda: breaking_change_findings(signals, impact, diff, scope=scope, index=index),
        ),
        (
            "deleted_symbol",
            lambda: deleted_symbol_findings(signals, impact, diff, scope=scope, index=index),
        ),
        (
            "security_tools",
            lambda: security_findings_from_tools(tool_findings, diff, scope=scope),
        ),
        (
            "missing_test",
            lambda: missing_test_findings(
                signals,
                test_analysis,
                scope=scope,
                index=index,
                locations=symbol_locations,
            ),
        ),
        (
            "complexity",
            lambda: complexity_findings(changed_symbols, scope=scope),
        ),
        (
            "cycle",
            lambda: cycle_findings(
                cycles if cycles is not None else index.cycles,
                diff,
                scope=scope,
                baseline_cycles=baseline_cycles,
            ),
        ),
        (
            "hotspot",
            lambda: hotspot_findings(hotspots, diff, scope=scope),
        ),
    )

    collected: dict[str, FindingCreate] = {}
    for name, rule in rules:
        try:
            produced = rule()
        except Exception:  # noqa: BLE001 - one broken rule must not lose the others
            logger.warning("rules.rule_failed", rule=name, exc_info=True)
            continue
        for finding in produced:
            if finding.dedupe_key in collected:
                continue
            collected[finding.dedupe_key] = finding
            record_finding(finding.severity.value, finding.source.value)
        logger.debug("rules.rule_completed", rule=name, findings=len(produced))

    findings = sorted(
        collected.values(),
        key=lambda item: (SEVERITY_ORDER.get(item.severity, 0), item.confidence),
        reverse=True,
    )
    logger.info(
        "rules.completed",
        pr_analysis_id=str(scope.pr_analysis_id),
        findings=len(findings),
    )
    return findings
