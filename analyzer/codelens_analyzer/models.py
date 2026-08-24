from __future__ import annotations

# Core data structures shared by every part of the CodeLens analyzer.
#
# This module is intentionally dependency-free (standard library only) so that it can be
# imported by parsers, extractors, the graph builder, the git layer and the backend
# application without dragging in tree-sitter, networkx or GitPython.
#
# Node identity
# -------------
# The dependency graph, the REST API and the frontend all address symbols with the same
# string identity, produced here by `node_id` and `file_node_id`:
#
#     "services/draft.py::DraftService.calculate"     # a symbol node
#     "file::services/draft.py"                       # a file node
#
# File paths are always *repository-relative POSIX paths* (forward slashes, no leading
# "./"). Never put an absolute path in a node id.
import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

__all__ = [
    "FILE_NODE_PREFIX",
    "NODE_ID_SEPARATOR",
    "DiffResult",
    "DiscoveredFile",
    "FileDiff",
    "IndexStats",
    "LocCounts",
    "ParsedCall",
    "ParsedEndpoint",
    "ParsedFile",
    "ParsedImport",
    "ParsedInheritance",
    "ParsedSymbol",
    "RepositoryAnalysis",
    "Resolution",
    "SourceSpan",
    "SymbolMetrics",
    "TestLink",
    "content_hash",
    "file_node_id",
    "node_id",
]

#: Separator between the file path and the qualified name inside a symbol node id.
NODE_ID_SEPARATOR = "::"

#: Prefix used for file-level graph nodes.
FILE_NODE_PREFIX = "file::"


# ---------------------------------------------------------------------------
# Identity helpers
# ---------------------------------------------------------------------------


def node_id(file_path: str, qualified_name: str) -> str:
    """Return the canonical graph node id for a symbol.

    Args:
        file_path: Repository-relative POSIX path of the file declaring the symbol.
        qualified_name: Dotted (Python) or slash/dot (JS/TS) qualified symbol name.

    Returns:
        ``"{file_path}::{qualified_name}"`` — the exact format consumed by the API and
        the frontend graph renderer.
    """
    return f"{file_path}{NODE_ID_SEPARATOR}{qualified_name}"


def file_node_id(path: str) -> str:
    """Return the canonical graph node id for a file.

    Args:
        path: Repository-relative POSIX path of the file.

    Returns:
        ``"file::{path}"``.
    """
    return f"{FILE_NODE_PREFIX}{path}"


def content_hash(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of ``data``.

    Used for ``files.content_hash`` (64 chars) and for symbol body fingerprints, so that
    unchanged files and unchanged function bodies can be detected between two commits.
    """
    return hashlib.sha256(data).hexdigest()


def _coerce_confidence(value: float, field_name: str = "confidence") -> float:
    """Clamp a confidence-like value into ``0.0..1.0``.

    Raises:
        TypeError: If ``value`` is not a real number. This deliberately fails loudly when
            positional arguments are supplied in the wrong order.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{field_name} must be a number in 0.0..1.0, got {value!r}")
    return min(1.0, max(0.0, float(value)))


# ---------------------------------------------------------------------------
# Parse results
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class SourceSpan:
    """Byte and line extent of a syntax node inside its source file.

    Lines are 1-based and inclusive; bytes are 0-based, ``end_byte`` exclusive — matching
    tree-sitter's own convention after the +1 line adjustment done by the parsers.
    """

    start_line: int
    end_line: int
    start_byte: int
    end_byte: int

    @property
    def line_count(self) -> int:
        """Number of source lines covered by this span (always at least 1)."""
        return max(1, self.end_line - self.start_line + 1)


@dataclass(slots=True)
class ParsedSymbol:
    """A declaration extracted from a source file (function, class, method, ...).

    ``symbol_type`` holds a :class:`app.models.enums.SymbolType` *value* (for example
    ``"function"``); the analyzer stays free of any backend import by using plain strings.
    """

    name: str
    qualified_name: str
    symbol_type: str
    span: SourceSpan
    language: str
    signature: str | None = None
    parent_qualified_name: str | None = None
    docstring: str | None = None
    decorators: list[str] = field(default_factory=list)
    parameters: list[str] = field(default_factory=list)
    return_type: str | None = None
    is_exported: bool = True
    is_async: bool = False
    is_test: bool = False
    body_fingerprint: str | None = None


@dataclass(slots=True)
class ParsedImport:
    """An import statement.

    ``names`` holds ``(imported_name, alias)`` pairs; ``alias`` is ``None`` when the symbol
    is imported under its own name. For ``import x as y`` style module imports the module
    alias goes in :attr:`alias` and ``names`` stays empty.
    """

    module: str
    names: list[tuple[str, str | None]] = field(default_factory=list)
    alias: str | None = None
    is_relative: bool = False
    level: int = 0
    line: int = 0
    raw: str = ""
    is_type_only: bool = False


@dataclass(slots=True)
class ParsedCall:
    """A call site discovered inside a file.

    ``callee`` is the textual callee (``"calculate_draft"`` or ``"service.calculate"``),
    ``receiver`` the object expression for method calls, and ``enclosing_qualified_name``
    the symbol the call appears in — the source side of a ``CALLS`` relationship.
    """

    callee: str
    receiver: str | None = None
    enclosing_qualified_name: str | None = None
    line: int = 0
    argument_count: int = 0
    is_method: bool = False


@dataclass(slots=True)
class ParsedInheritance:
    """A base-class / implemented-interface edge.

    ``kind`` is ``"extends"`` or ``"implements"``, mapping onto the matching
    ``RelationshipType`` value.
    """

    child_qualified_name: str
    base_name: str
    kind: str = "extends"
    line: int = 0


@dataclass(slots=True)
class ParsedEndpoint:
    """An HTTP route exposed by the repository (FastAPI, Flask, Express, Next.js, ...)."""

    method: str
    path: str
    handler_qualified_name: str
    framework: str
    line: int = 0


@dataclass(slots=True)
class ParsedFile:
    """Everything the analyzer knows about a single source file after parsing."""

    path: str
    language: str
    content_hash: str
    size_bytes: int
    loc: int
    is_test: bool = False
    symbols: list[ParsedSymbol] = field(default_factory=list)
    imports: list[ParsedImport] = field(default_factory=list)
    calls: list[ParsedCall] = field(default_factory=list)
    inheritance: list[ParsedInheritance] = field(default_factory=list)
    endpoints: list[ParsedEndpoint] = field(default_factory=list)
    parse_errors: list[str] = field(default_factory=list)

    @property
    def node_id(self) -> str:
        """Graph node id of this file (``"file::{path}"``)."""
        return file_node_id(self.path)

    def symbol_node_id(self, qualified_name: str) -> str:
        """Graph node id of a symbol declared in this file."""
        return node_id(self.path, qualified_name)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation of this parsed file.

        Tuples inside :attr:`ParsedImport.names` are converted to lists so the result
        round-trips through ``json.dumps`` and can be stored directly in a JSONB column.
        """
        data: dict[str, Any] = asdict(self)
        for imported in data["imports"]:
            imported["names"] = [list(pair) for pair in imported["names"]]
        return data


# ---------------------------------------------------------------------------
# Diff results
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FileDiff:
    """Per-file result of a two-commit git diff.

    ``change_type`` holds a :class:`app.models.enums.ChangeType` value
    (``"added"``, ``"modified"``, ``"deleted"``, ``"renamed"``). ``added_lines`` and
    ``removed_lines`` contain 1-based line numbers in the head and base revisions
    respectively.
    """

    path: str
    change_type: str
    old_path: str | None = None
    added_lines: set[int] = field(default_factory=set)
    removed_lines: set[int] = field(default_factory=set)
    additions: int = 0
    deletions: int = 0
    is_binary: bool = False
    patch: str = ""


@dataclass(slots=True)
class DiffResult:
    """The complete diff between a base and a head commit."""

    base_sha: str
    head_sha: str
    files: list[FileDiff] = field(default_factory=list)
    additions: int = 0
    deletions: int = 0

    @property
    def changed_paths(self) -> list[str]:
        """Head-revision paths of every non-deleted file touched by the diff."""
        return [f.path for f in self.files if f.change_type != "deleted"]


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class SymbolMetrics:
    """Static quality metrics for one symbol.

    Field names mirror the ``symbol_metrics`` table so a row can be built with
    ``SymbolMetrics(...)`` and persisted without renaming anything.
    """

    qualified_name: str
    file_path: str
    cyclomatic_complexity: int = 1
    cognitive_complexity: int = 0
    loc: int = 0
    parameter_count: int = 0
    max_nesting_depth: int = 0
    fan_in: int = 0
    fan_out: int = 0
    instability: float = 0.0
    maintainability_index: float = 100.0

    @property
    def node_id(self) -> str:
        """Graph node id these metrics belong to."""
        return node_id(self.file_path, self.qualified_name)


@dataclass(slots=True)
class LocCounts:
    """Line counts for a source file, as returned by ``metrics.loc.count_loc``."""

    code: int = 0
    comment: int = 0
    blank: int = 0
    total: int = 0


# ---------------------------------------------------------------------------
# Test linkage and symbol resolution
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class TestLink:
    """A ``TESTS`` relationship candidate between a test symbol and its target.

    ``confidence`` is ``0.0..1.0``: a direct import + call of the target scores near 1.0,
    while a pure naming heuristic (``test_calculate_draft`` -> ``calculate_draft``) scores
    lower.
    """

    test_qualified_name: str
    target_qualified_name: str
    confidence: float = 1.0
    test_path: str = ""

    def __post_init__(self) -> None:
        """Clamp :attr:`confidence` into ``0.0..1.0``."""
        self.confidence = _coerce_confidence(self.confidence)


@dataclass(slots=True)
class Resolution:
    """The outcome of resolving an import or a call to a concrete symbol.

    An unresolved attempt is represented by ``target_qualified_name=None`` and
    ``confidence=0.0`` (see :meth:`unresolved`), never by an exception.

    ``strategy`` records *how* the target was found (``"exact"``, ``"import_alias"``,
    ``"relative_import"``, ``"same_file"``, ``"unique_name"``, ``"heuristic"``,
    ``"unresolved"``); it is stored as evidence so low-confidence edges can be audited.

    Note:
        Field order is ``(target_qualified_name, target_path, confidence, strategy)``.
        Prefer keyword arguments — a mis-ordered positional call raises ``TypeError``
        from the confidence check rather than silently producing a bad edge.
    """

    target_qualified_name: str | None = None
    target_path: str | None = None
    confidence: float = 0.0
    strategy: str = "unresolved"

    def __post_init__(self) -> None:
        """Clamp :attr:`confidence` into ``0.0..1.0``."""
        self.confidence = _coerce_confidence(self.confidence)

    @property
    def resolved(self) -> bool:
        """True when a concrete target symbol was identified."""
        return self.target_qualified_name is not None

    @property
    def node_id(self) -> str | None:
        """Graph node id of the resolved target, or ``None`` when unresolved."""
        if self.target_qualified_name is None or self.target_path is None:
            return None
        return node_id(self.target_path, self.target_qualified_name)

    @classmethod
    def unresolved(cls, strategy: str = "unresolved") -> Resolution:
        """Return the canonical 'no target found' resolution."""
        return cls(target_qualified_name=None, target_path=None, confidence=0.0, strategy=strategy)


# ---------------------------------------------------------------------------
# Repository-level results
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class DiscoveredFile:
    """A candidate file found while walking a cloned repository.

    Produced by file discovery *before* parsing: ``language`` comes from
    :func:`codelens_analyzer.languages.detect_language` and the three boolean flags from
    the matching ``is_*_path`` predicates.
    """

    path: str
    absolute_path: str
    language: str = "unknown"
    size_bytes: int = 0
    content_hash: str = ""
    is_test: bool = False
    is_generated: bool = False
    is_vendored: bool = False


@dataclass(slots=True)
class IndexStats:
    """Counters describing one indexing run, surfaced on jobs and repository versions."""

    files_parsed: int = 0
    files_skipped: int = 0
    symbols: int = 0
    relationships: int = 0
    resolved_edges: int = 0
    unresolved_edges: int = 0
    parse_errors: int = 0
    duration_ms: int = 0

    @property
    def resolution_rate(self) -> float:
        """Fraction of relationship edges that were resolved to a concrete symbol."""
        total = self.resolved_edges + self.unresolved_edges
        return self.resolved_edges / total if total else 0.0


@dataclass(slots=True)
class RepositoryAnalysis:
    """The complete result of analysing a repository working tree.

    ``graph`` is a ``codelens_analyzer.graph.model.DependencyGraph``; it is typed as
    ``Any`` here so that importing :mod:`codelens_analyzer.models` never pulls in
    networkx. ``metrics`` is keyed by symbol node id (see :func:`node_id`) and ``cycles``
    lists dependency cycles as ordered lists of node ids.
    """

    files: list[ParsedFile] = field(default_factory=list)
    graph: Any = None
    metrics: dict[str, SymbolMetrics] = field(default_factory=dict)
    cycles: list[list[str]] = field(default_factory=list)
    endpoints: list[ParsedEndpoint] = field(default_factory=list)
    test_links: list[TestLink] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    stats: IndexStats = field(default_factory=IndexStats)
