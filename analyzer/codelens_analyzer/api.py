from __future__ import annotations

# The analyzer's public facade — one import site for the whole code-intelligence engine.
#
# Every other module in this package does one job well and knows nothing about the order
# the jobs run in. This module owns that order, and it is the only place where the full
# pipeline is written down:
#
#     discover   SafeWalk over the checkout (symlink-proof, size/count/LOC limited)
#     parse      ThreadPoolExecutor over the parseable files. tree-sitter releases the
#                GIL while it parses and every file is independent, so threads (not
#                processes) give real parallelism without paying to pickle syntax trees.
#                Per-symbol complexity metrics are computed *inside* the worker, while
#                the tree for that file is still alive, so no tree outlives its task.
#     endpoints  HTTP routes, before the graph is built — `graph.builder` turns
#                `ParsedFile.endpoints` into `exposes` edges, so detection has to happen
#                first (see the note in `analyze_repository`).
#     index      SymbolIndex over every declaration in the repository
#     imports    ImportResolver: module specifier -> repository file
#     calls      CallResolver: call site -> concrete declaration, with a confidence
#     graph      DependencyGraph (dependent -> dependency), then test edges
#     metrics    per-symbol complexity merged with graph-derived fan-in/fan-out
#     cycles     bounded dependency-cycle enumeration
#
# Two rules govern everything here:
#
#   1. **A single bad file never fails a repository.** Unreadable bytes, a missing
#      grammar, a hostile path, a parser bug, a resolver bug — each is caught, appended to
#      `RepositoryAnalysis.errors` as a human-readable line, and the scan continues. The
#      only way to get an exception out of `analyze_repository` is to hand it something
#      that is not a filesystem path at all.
#   2. **Optional dependencies degrade, they do not fail.** Missing tree-sitter grammars
#      produce files with `parse_errors` and no symbols; an unimportable graph subpackage
#      produces `RepositoryAnalysis.graph is None` with an error line, which every
#      consumer (including the test suite's `graph` fixture) treats as a supported state.
#
# Nothing in this module — or anything it calls — executes analysed repository code or
# opens a network connection. Files are opened read-only and parsed.
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .embeddings.chunking import DEFAULT_MAX_CHARS, chunk_symbols
from .extractors.endpoints import detect_endpoints as detect_file_endpoints
from .extractors.tests import link_tests_to_targets
from .git.diff import diff_symbols
from .languages import (
    PARSEABLE_LANGUAGES,
    detect_language,
    is_test_path,
    normalize_path,
)
from .models import (
    DiscoveredFile,
    IndexStats,
    ParsedFile,
    RepositoryAnalysis,
    Resolution,
    SymbolMetrics,
    TestLink,
    content_hash,
    node_id,
)
from .parsers.registry import get_parser
from .resolver.call_resolver import CallResolver, ResolverStats
from .resolver.import_resolver import ImportResolver
from .resolver.symbol_index import SymbolIndex
from .security.limits import (
    DEFAULT_LIMITS,
    RepoLimits,
    SafeWalk,
    SecurityLimitError,
    check_file,
    is_safe_path,
)

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from .embeddings.chunking import CodeChunk
    from .git.diff import SymbolChange
    from .graph.model import DependencyGraph
    from .models import DiffResult

logger = logging.getLogger(__name__)

__all__ = [
    "ANALYSIS_STAGES",
    "DEFAULT_CYCLE_LIMIT",
    "DEFAULT_MAX_WORKERS",
    "MAX_RETAINED_SOURCE_BYTES",
    "analyze_changed",
    "analyze_repository",
    "chunk_repository",
    "graph_from_analysis",
    "parse_file",
    "parse_source",
]

#: Ordered names of every pipeline stage :func:`analyze_repository` can run, in the order
#: it runs them. A run with ``build_graph=False`` (and friends) executes a subset; the
#: ``progress`` callback always reports against the number of stages actually planned.
ANALYSIS_STAGES: tuple[str, ...] = (
    "discover",
    "parse",
    "endpoints",
    "index",
    "imports",
    "calls",
    "graph",
    "metrics",
    "tests",
    "cycles",
)

#: Default size of the parse thread pool. Four threads saturate the tree-sitter C parser
#: on a typical CI runner without starving the rest of the worker process.
DEFAULT_MAX_WORKERS = 4

#: Upper bound on the number of dependency cycles reported in ``RepositoryAnalysis.cycles``.
DEFAULT_CYCLE_LIMIT = 50

#: Ceiling on the decoded source text kept in memory during one analysis. The endpoint
#: detectors and the resolver's ``inferred-receiver`` strategy both read file text; past
#: this budget the remaining files are analysed without it rather than risking the worker.
MAX_RETAINED_SOURCE_BYTES = 64 * 1024 * 1024

#: Relationship types that express containment rather than dependency. They are excluded
#: from symbol coupling: otherwise every declaration would inherit a dependant from the
#: file node that declares it.
_CONTAINMENT_EDGE_TYPES = frozenset({"contains", "declares", "defines"})

#: Cap on ``RepositoryAnalysis.errors``. A repository that produces thousands of failures
#: has one systemic problem, not thousands of interesting ones, and the list is surfaced in
#: an API response.
_MAX_ERRORS = 200


# ---------------------------------------------------------------------------
# Lazily imported optional subpackages
# ---------------------------------------------------------------------------


@cache
def _graph_api() -> Any | None:
    """Return the :mod:`codelens_analyzer.graph` package, or ``None`` if unimportable.

    The graph subpackage prefers networkx but ships its own adjacency fallback, so this
    normally succeeds. It is still guarded: on a broken install the analyzer must still
    return parsed files, symbols and metrics instead of raising at import time.
    """
    try:
        from . import graph as graph_api
    except Exception as exc:  # pragma: no cover - only on a broken install
        logger.warning(
            "dependency-graph subpackage unavailable (%s: %s); analysis will omit the graph",
            type(exc).__name__,
            exc,
        )
        return None
    return graph_api


@cache
def _metrics_api() -> Any | None:
    """Return the :mod:`codelens_analyzer.metrics` package, or ``None`` if unimportable."""
    try:
        from . import metrics as metrics_api
    except Exception as exc:  # pragma: no cover - only on a broken install
        logger.warning(
            "metrics subpackage unavailable (%s: %s); analysis will omit symbol metrics",
            type(exc).__name__,
            exc,
        )
        return None
    return metrics_api


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _count_lines(data: bytes) -> int:
    """Return the physical line count of ``data`` (a trailing partial line counts)."""
    if not data:
        return 0
    lines = data.count(b"\n")
    return lines if data.endswith(b"\n") else lines + 1


def _placeholder_file(data: bytes, path: str, language: str, reason: str) -> ParsedFile:
    """Return a symbol-free :class:`ParsedFile` explaining why nothing was extracted.

    Used when no parser exists for the file's language, so callers still get the
    file-level facts (hash, size, LOC, test classification) that the ``files`` table
    needs.
    """
    return ParsedFile(
        path=path,
        language=language or "unknown",
        content_hash=content_hash(data),
        size_bytes=len(data),
        loc=_count_lines(data),
        is_test=is_test_path(path),
        parse_errors=[reason],
    )


def _record(errors: list[str], message: str) -> None:
    """Append ``message`` to ``errors``, keeping the list bounded."""
    if len(errors) < _MAX_ERRORS:
        errors.append(message)
    elif len(errors) == _MAX_ERRORS:
        errors.append(f"... further errors suppressed after {_MAX_ERRORS} entries")


def _notify(
    progress: Callable[[str, int, int], None] | None, stage: str, done: int, total: int
) -> None:
    """Invoke the progress callback, swallowing anything it raises."""
    if progress is None:
        return
    try:
        progress(stage, done, total)
    except Exception:  # pragma: no cover - a bad callback must not fail an analysis
        logger.warning("progress callback failed for stage '%s'", stage, exc_info=True)


def _plan_stages(
    *, compute_metrics: bool, detect_endpoints: bool, link_tests: bool, build_graph: bool
) -> tuple[str, ...]:
    """Return the subset of :data:`ANALYSIS_STAGES` a given run will execute."""
    skipped: set[str] = set()
    if not detect_endpoints:
        skipped.add("endpoints")
    if not build_graph:
        skipped.update({"graph", "cycles"})
    if not compute_metrics:
        skipped.add("metrics")
    if not link_tests:
        skipped.add("tests")
    return tuple(stage for stage in ANALYSIS_STAGES if stage not in skipped)


# ---------------------------------------------------------------------------
# Single-file parsing
# ---------------------------------------------------------------------------


def parse_source(source: bytes, path: str, language: str | None = None) -> ParsedFile:
    """Parse one in-memory source buffer.

    Args:
        source: Raw file bytes, exactly as read from disk or from git. ``str`` is not
            accepted: the parsers own the decoding so that a latin-1 file cannot be
            silently re-encoded.
        path: Repository-relative path. Drives language detection, ``is_test``
            classification and the resulting ``ParsedFile.path`` (normalised to POSIX).
        language: Optional analyzer language value (``"python"``, ``"tsx"``, ...).
            Detected from ``path`` and the ``#!`` line when omitted.

    Returns:
        A :class:`~codelens_analyzer.models.ParsedFile`. It always comes back — a file
        whose language has no parser (JSON, Markdown, an unknown extension) yields a
        symbol-free result whose ``parse_errors`` says so, and a syntax error yields the
        symbols that *were* recoverable plus an error entry. This never raises.

    Note:
        :func:`codelens_analyzer.parsers.registry.parse_source` returns ``None`` for a
        language it has no parser for. This facade deliberately does not: the file-level
        facts (hash, size, LOC) are useful even with no symbols, and callers get one
        return type instead of two.
    """
    data = bytes(source or b"")
    relative_path = normalize_path(path)
    resolved = (language or "").strip() or detect_language(relative_path, data)
    parser = get_parser(resolved)
    if parser is None:
        logger.debug("no parser for %s (language=%s)", relative_path, resolved or "unknown")
        return _placeholder_file(
            data,
            relative_path,
            resolved,
            f"no parser available for language '{resolved or 'unknown'}'",
        )
    try:
        return parser.parse(data, relative_path)
    except Exception as exc:  # pragma: no cover - LanguageParser.parse contains its own
        logger.exception("parser %r failed on %s", parser, relative_path)
        return _placeholder_file(
            data, relative_path, resolved, f"parse failed: {type(exc).__name__}: {exc}"
        )


def parse_file(path: Path, root: Path) -> ParsedFile | None:
    """Read and parse one file from a checkout.

    Args:
        path: The file to parse. May be absolute or relative to the process CWD.
        root: Repository root ``path`` must live under. The containment check uses
            :func:`codelens_analyzer.security.limits.is_safe_path`, so a symlink pointing
            out of the checkout is refused.

    Returns:
        The parse result, or ``None`` when the file is outside ``root``, cannot be read,
        or its language has no parser. Never raises.
    """
    file_path = Path(path)
    root_path = Path(root)

    if not is_safe_path(root_path, file_path):
        logger.warning("refusing to parse %s: it does not resolve inside %s", file_path, root_path)
        return None

    try:
        relative = os.path.relpath(str(file_path), str(root_path))
    except ValueError as exc:  # different Windows drives
        logger.warning("cannot relativise %s against %s: %s", file_path, root_path, exc)
        return None
    relative_path = normalize_path(relative)
    if not relative_path or relative_path.startswith("../"):
        logger.warning("refusing to parse %s: outside %s", file_path, root_path)
        return None

    language = detect_language(relative_path)
    if get_parser(language) is None:
        logger.debug("skipping %s: no parser for language '%s'", relative_path, language)
        return None

    try:
        data = file_path.read_bytes()
    except OSError as exc:
        logger.warning("cannot read %s: %s", file_path, exc)
        return None

    return parse_source(data, relative_path, language)


# ---------------------------------------------------------------------------
# Repository analysis — discovery
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Discovery:
    """What the discovery stage found, plus why it stopped early if it did."""

    files: list[DiscoveredFile] = field(default_factory=list)
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def _discover(root: Path, limits: RepoLimits, *, compute_hash: bool) -> _Discovery:
    """Walk ``root`` with :class:`SafeWalk`, degrading to a partial inventory on a limit.

    ``compute_hash`` streams every candidate file once to fill ``content_hash`` and to
    enforce :attr:`RepoLimits.max_total_loc`; it is disabled when only a handful of
    explicitly named files will be parsed, because then the walk exists solely to give the
    import resolver the repository's file list.
    """
    result = _Discovery()
    walker = SafeWalk(root, limits, compute_hash=compute_hash)
    try:
        for discovered in walker:
            result.files.append(discovered)
    except SecurityLimitError as exc:
        _record(result.errors, f"repository walk stopped by a safety limit: {exc}")
    except OSError as exc:  # pragma: no cover - platform dependent
        _record(result.errors, f"repository walk failed: {exc}")

    stats = walker.stats
    result.skipped = stats.files_skipped
    if stats.read_errors:
        _record(result.errors, f"{stats.read_errors} path(s) could not be read during the walk")
    if stats.unsafe_paths:
        _record(
            result.errors,
            f"{stats.unsafe_paths} path(s) refused for escaping the repository root",
        )
    if stats.oversized:
        _record(result.errors, f"{stats.oversized} file(s) skipped for exceeding the size limit")
    logger.info(
        "discovered %d file(s) under %s (%d skipped, %d dirs skipped)",
        len(result.files),
        root,
        stats.files_skipped,
        stats.dirs_skipped,
    )
    return result


@dataclass(slots=True)
class _ParseTask:
    """One unit of work for the parse stage."""

    path: str
    absolute_path: str
    language: str


@dataclass(slots=True)
class _ParseResult:
    """The outcome of one parse task; ``parsed`` is ``None`` when nothing was produced."""

    path: str
    parsed: ParsedFile | None = None
    metrics: dict[str, SymbolMetrics] = field(default_factory=dict)
    source: str | None = None
    error: str | None = None


def _select_tasks(
    discovered: Sequence[DiscoveredFile], paths: Iterable[str] | None
) -> tuple[list[_ParseTask], int]:
    """Return the parse tasks for a discovery result, plus how many files were skipped.

    Only languages in :data:`codelens_analyzer.languages.PARSEABLE_LANGUAGES` produce a
    task; configuration and documentation files are counted as skipped. When ``paths`` is
    given, everything outside it is ignored entirely (it is neither parsed nor counted as
    skipped — the caller asked for a subset, not for a partial repository).
    """
    wanted: set[str] | None = None
    if paths is not None:
        wanted = {normalize_path(str(candidate)) for candidate in paths}
        wanted.discard("")

    tasks: list[_ParseTask] = []
    skipped = 0
    for item in discovered:
        if wanted is not None and item.path not in wanted:
            continue
        if item.language not in PARSEABLE_LANGUAGES:
            skipped += 1
            continue
        tasks.append(
            _ParseTask(path=item.path, absolute_path=item.absolute_path, language=item.language)
        )
    return tasks, skipped


def _parse_task(task: _ParseTask, *, compute_metrics: bool, keep_source: bool) -> _ParseResult:
    """Parse one file and, while its syntax tree is alive, compute its symbol metrics.

    Runs on a worker thread. Every failure mode is turned into a ``_ParseResult`` carrying
    an ``error`` string; nothing propagates out of the pool.
    """
    try:
        data = Path(task.absolute_path).read_bytes()
    except OSError as exc:
        return _ParseResult(path=task.path, error=f"{task.path}: cannot read file ({exc})")

    parser = get_parser(task.language)
    if parser is None:
        logger.debug("no parser for %s (language=%s)", task.path, task.language)
        return _ParseResult(path=task.path)

    try:
        output = parser.parse_detailed(data, task.path)
    except Exception as exc:  # pragma: no cover - parse_detailed contains its own failures
        logger.exception("parsing %s failed", task.path)
        return _ParseResult(
            path=task.path,
            parsed=_placeholder_file(
                data, task.path, task.language, f"parse failed: {type(exc).__name__}: {exc}"
            ),
            error=f"{task.path}: parse failed ({type(exc).__name__}: {exc})",
        )

    metrics: dict[str, SymbolMetrics] = {}
    if compute_metrics:
        metrics_api = _metrics_api()
        if metrics_api is not None:
            try:
                metrics = metrics_api.compute_symbol_metrics(output)
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("symbol metrics failed for %s", task.path)
                return _ParseResult(
                    path=task.path,
                    parsed=output.file,
                    source=_decode(output, data) if keep_source else None,
                    error=f"{task.path}: symbol metrics failed ({type(exc).__name__}: {exc})",
                )

    return _ParseResult(
        path=task.path,
        parsed=output.file,
        metrics=metrics,
        source=_decode(output, data) if keep_source else None,
    )


def _decode(output: Any, data: bytes) -> str:
    """Decode the bytes a parse actually saw, falling back to the raw file bytes."""
    raw: bytes = getattr(output, "source", b"") or data
    return raw.decode("utf-8", "replace")


def _parse_all(
    tasks: Sequence[_ParseTask],
    *,
    compute_metrics: bool,
    keep_source: bool,
    max_workers: int,
) -> list[_ParseResult]:
    """Parse every task, in parallel when it is worth the thread pool.

    Results come back in task order, so two runs over the same tree produce byte-identical
    output — important because the graph, the metrics dictionary and the stats are all
    derived from this list.
    """
    if not tasks:
        return []

    workers = max(1, min(int(max_workers or 1), len(tasks)))
    if workers == 1:
        return [
            _parse_task(task, compute_metrics=compute_metrics, keep_source=keep_source)
            for task in tasks
        ]

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="codelens-parse") as pool:
        return list(
            pool.map(
                lambda task: _parse_task(
                    task, compute_metrics=compute_metrics, keep_source=keep_source
                ),
                tasks,
            )
        )


# ---------------------------------------------------------------------------
# Repository analysis — resolution
# ---------------------------------------------------------------------------


def _resolve_imports(
    files: Sequence[ParsedFile],
    resolver: ImportResolver,
    resolutions: dict[str, Resolution] | None,
    errors: list[str],
    key_builder: Any | None,
) -> int:
    """Resolve every import statement, returning how many landed on a repository file.

    When ``key_builder`` (``graph.builder.import_key``) is available the module-level
    resolutions are stored in ``resolutions`` so the graph builder uses the real resolver
    instead of its own fallback. Name-level keys are deliberately *not* stored: an import
    resolution targets a file and carries an empty ``target_qualified_name``, which the
    builder would turn into a bogus ``"path::"`` symbol node.
    """
    resolved = 0
    for parsed in files:
        for imported in parsed.imports:
            try:
                resolution = resolver.resolve_detailed(imported, parsed.path, parsed.language)
            except Exception as exc:  # pragma: no cover - resolve_detailed is defensive
                _record(
                    errors,
                    f"{parsed.path}: import resolution failed for "
                    f"'{imported.module}' ({type(exc).__name__}: {exc})",
                )
                continue
            if not resolution.target_path:
                continue
            resolved += 1
            if resolutions is not None and key_builder is not None:
                resolutions[key_builder(parsed.path, imported, None)] = resolution
    return resolved


def _resolve_calls(
    files: Sequence[ParsedFile],
    resolver: CallResolver,
    resolutions: dict[str, Resolution] | None,
    errors: list[str],
    key_builder: Any | None,
) -> ResolverStats:
    """Resolve every call site and fold the outcome into a :class:`ResolverStats`.

    This is `CallResolver.resolve_all` re-keyed: the resolver keys its own output for
    caching, while the graph builder looks resolutions up by
    :func:`codelens_analyzer.graph.builder.call_key`. Doing the pass here keys it once,
    for the consumer that needs it, instead of resolving twice.
    """
    stats = ResolverStats()
    for parsed in files:
        for call in parsed.calls:
            try:
                resolution = resolver.resolve(call, parsed.path, parsed.language)
            except Exception as exc:  # pragma: no cover - resolve is defensive
                _record(
                    errors,
                    f"{parsed.path}: call resolution failed for "
                    f"'{call.callee}' ({type(exc).__name__}: {exc})",
                )
                continue
            stats.record(resolution)
            if resolutions is None or key_builder is None:
                continue
            key = key_builder(parsed.path, call)
            existing = resolutions.get(key)
            if existing is None:
                resolutions[key] = resolution
                continue
            stats.duplicate_keys += 1
            if resolution.confidence > existing.confidence:
                resolutions[key] = resolution
    logger.info(
        "call resolution: %d/%d resolved (%.1f%%), mean confidence %.2f",
        stats.resolved,
        stats.total,
        stats.resolution_rate * 100.0,
        stats.mean_confidence,
    )
    return stats


def _merge_graph_coupling(
    metrics: dict[str, SymbolMetrics],
    graph: Any,
    metrics_api: Any | None,
    graph_api: Any | None,
) -> None:
    """Fold graph-derived fan-in/fan-out/instability into the per-symbol metrics.

    ``compute_symbol_metrics`` leaves those three fields at zero because they are
    properties of the whole repository, not of one file. Coupling is counted per *distinct*
    neighbour and excludes containment (``defines``) edges, so a symbol does not inherit a
    dependant from the file that declares it.

    :func:`codelens_analyzer.metrics.coupling.coupling_metrics` is preferred because it
    also filters out file nodes; when only the graph subpackage is importable its
    ``fan_in_out`` is used instead, with the containment edge types filtered out by hand.
    """
    if graph is None or not metrics:
        return

    if metrics_api is not None:
        try:
            coupling = metrics_api.coupling_metrics(graph)
        except Exception:  # pragma: no cover - defensive
            logger.exception("coupling metrics failed; leaving fan-in/fan-out at zero")
            return
        for identifier, entry in coupling.items():
            target = metrics.get(identifier)
            if target is None:
                continue
            target.fan_in = entry.fan_in
            target.fan_out = entry.fan_out
            target.instability = entry.instability
        return

    if graph_api is None:
        return
    try:
        types = tuple(sorted(set(graph_api.EDGE_TYPES) - _CONTAINMENT_EDGE_TYPES))
        degrees = graph_api.fan_in_out(graph, types)
    except Exception:  # pragma: no cover - defensive
        logger.exception("graph fan-in/fan-out failed; leaving coupling at zero")
        return
    for identifier, (incoming, outgoing) in degrees.items():
        target = metrics.get(identifier)
        if target is None:
            continue
        target.fan_in = incoming
        target.fan_out = outgoing
        target.instability = graph_api.instability(incoming, outgoing)


def _baseline_metrics(files: Sequence[ParsedFile], metrics: dict[str, SymbolMetrics]) -> None:
    """Give every declared symbol a metrics row, even ones with no syntax tree.

    A file whose grammar is missing still contributes symbols when a future parser fills
    them in from another source, and the API expects ``metrics`` to cover the symbols it
    serves. Rows added here carry only what can be known without a tree.
    """
    for parsed in files:
        for symbol in parsed.symbols:
            key = node_id(parsed.path, symbol.qualified_name)
            if key in metrics:
                continue
            metrics[key] = SymbolMetrics(
                qualified_name=symbol.qualified_name,
                file_path=parsed.path,
                loc=symbol.span.line_count,
                parameter_count=len(symbol.parameters),
            )


def _edge_resolution_counts(graph: Any) -> tuple[int, int]:
    """Return ``(resolved_edges, unresolved_edges)`` for a built graph."""
    resolved = 0
    unresolved = 0
    try:
        edges = graph.edges()
    except Exception:  # pragma: no cover - defensive
        logger.exception("could not read graph edges for statistics")
        return 0, 0
    for edge in edges:
        if edge.resolved:
            resolved += 1
        else:
            unresolved += 1
    return resolved, unresolved


# ---------------------------------------------------------------------------
# Repository analysis
# ---------------------------------------------------------------------------


def analyze_repository(
    root: Path,
    *,
    paths: list[str] | None = None,
    limits: RepoLimits | None = None,
    compute_metrics: bool = True,
    detect_endpoints: bool = True,
    link_tests: bool = True,
    build_graph: bool = True,
    max_workers: int = DEFAULT_MAX_WORKERS,
    progress: Callable[[str, int, int], None] | None = None,
) -> RepositoryAnalysis:
    """Analyse a repository working tree end to end.

    Args:
        root: Path of the checkout to analyse. Nothing outside it is ever read.
        paths: Optional repository-relative paths to restrict *parsing* to. The rest of
            the tree is still walked, because import resolution needs the repository's
            full file list to tell ``from app.services import draft`` (internal) from
            ``import fastapi`` (external).
        limits: Safety ceilings for the walk (size, file count, path depth, total LOC).
            :data:`codelens_analyzer.security.limits.DEFAULT_LIMITS` when omitted. A limit
            that trips truncates the analysis and adds a line to ``errors``; it never
            raises.
        compute_metrics: Compute per-symbol complexity and merge graph coupling into it.
        detect_endpoints: Run HTTP endpoint detection and populate
            ``ParsedFile.endpoints`` / ``RepositoryAnalysis.endpoints``.
        link_tests: Infer ``TESTS`` links and add the matching graph edges.
        build_graph: Build the dependency graph. With ``False`` — or when the graph
            subpackage cannot be imported — ``RepositoryAnalysis.graph`` is ``None``,
            ``cycles`` is empty and ``relationships`` counts nothing; every other field is
            still populated.
        max_workers: Size of the parse thread pool. ``1`` parses on the calling thread.
        progress: Optional ``callback(stage, done, total)``, invoked once as each stage
            finishes with the number of stages completed and the number planned for this
            run (see :data:`ANALYSIS_STAGES`). Anything the callback raises is logged and
            ignored.

    Returns:
        A fully populated :class:`~codelens_analyzer.models.RepositoryAnalysis`: parsed
        files, the dependency graph, per-symbol metrics, dependency cycles, endpoints,
        test links, human-readable ``errors`` and an
        :class:`~codelens_analyzer.models.IndexStats`.

    Note:
        Endpoint detection runs *before* the graph is built, not after: the graph builder
        reads ``ParsedFile.endpoints`` to emit endpoint nodes and their ``exposes`` edges,
        so a later pass would leave the routes out of the graph. Detection is idempotent,
        so re-running it on the result is harmless.
    """
    started = time.perf_counter()
    analysis = RepositoryAnalysis()
    errors = analysis.errors
    root_path = Path(root)

    resolved_limits = limits if limits is not None else DEFAULT_LIMITS
    graph_api = _graph_api() if build_graph else None
    metrics_api = _metrics_api() if compute_metrics else None

    stages = _plan_stages(
        compute_metrics=compute_metrics,
        detect_endpoints=detect_endpoints,
        link_tests=link_tests,
        build_graph=build_graph and graph_api is not None,
    )
    total_stages = len(stages)
    completed = 0

    def finished(stage: str) -> None:
        """Mark ``stage`` complete and report progress."""
        nonlocal completed
        completed += 1
        _notify(progress, stage, completed, total_stages)

    if not root_path.is_dir():
        _record(errors, f"repository root is not a directory: {root_path}")
        analysis.stats = IndexStats(duration_ms=_elapsed_ms(started))
        logger.warning("analysis aborted: %s is not a directory", root_path)
        return analysis

    if build_graph and graph_api is None:
        _record(errors, "dependency graph unavailable: the graph subpackage failed to import")
    if compute_metrics and metrics_api is None:
        _record(errors, "symbol metrics unavailable: the metrics subpackage failed to import")

    # ---- discover ----
    discovery = _discover(root_path, resolved_limits, compute_hash=paths is None)
    for message in discovery.errors:
        _record(errors, message)
    inventory = [item.path for item in discovery.files]
    tasks, unparseable = _select_tasks(discovery.files, paths)
    finished("discover")

    # ---- parse ----
    results = _parse_all(
        tasks,
        compute_metrics=compute_metrics and metrics_api is not None,
        keep_source=True,
        max_workers=max_workers,
    )
    files: list[ParsedFile] = []
    metrics: dict[str, SymbolMetrics] = {}
    sources: dict[str, str] = {}
    retained = 0
    for result in results:
        if result.error is not None:
            _record(errors, result.error)
        if result.parsed is None:
            unparseable += 1
            continue
        files.append(result.parsed)
        metrics.update(result.metrics)
        if result.source is not None and retained < MAX_RETAINED_SOURCE_BYTES:
            sources[result.parsed.path] = result.source
            retained += len(result.source)
    if retained >= MAX_RETAINED_SOURCE_BYTES:
        _record(
            errors,
            "source-text budget exhausted; endpoint detection and receiver inference "
            "were skipped for the remaining files",
        )
    analysis.files = files
    finished("parse")

    # ---- endpoints ----
    if detect_endpoints:
        endpoints = []
        for parsed in files:
            try:
                parsed.endpoints = detect_file_endpoints(parsed, sources.get(parsed.path))
            except Exception as exc:  # pragma: no cover - detect_endpoints is defensive
                _record(
                    errors,
                    f"{parsed.path}: endpoint detection failed " f"({type(exc).__name__}: {exc})",
                )
                continue
            endpoints.extend(parsed.endpoints)
        analysis.endpoints = endpoints
        finished("endpoints")

    # ---- index ----
    try:
        index = SymbolIndex(files)
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("symbol index construction failed")
        _record(errors, f"symbol index construction failed ({type(exc).__name__}: {exc})")
        index = SymbolIndex()
    finished("index")

    # ---- imports ----
    resolutions: dict[str, Resolution] | None = {} if graph_api is not None else None
    try:
        import_resolver = ImportResolver.from_repository(
            root_path, inventory or [f.path for f in files]
        )
    except Exception as exc:  # pragma: no cover - from_repository degrades internally
        logger.exception("import resolver construction failed")
        _record(errors, f"import resolver construction failed ({type(exc).__name__}: {exc})")
        import_resolver = ImportResolver([f.path for f in files])
    internal_imports = _resolve_imports(
        files,
        import_resolver,
        resolutions,
        errors,
        getattr(graph_api, "import_key", None),
    )
    finished("imports")

    # ---- calls ----
    call_resolver = CallResolver(index, import_resolver, files, sources=sources)
    resolver_stats = _resolve_calls(
        files, call_resolver, resolutions, errors, getattr(graph_api, "call_key", None)
    )
    finished("calls")

    # ---- graph ----
    graph: Any = None
    if graph_api is not None:
        try:
            graph = graph_api.build_graph(files, resolutions)
            graph_api.annotate_metrics(graph)
        except Exception as exc:
            logger.exception("dependency graph construction failed")
            _record(errors, f"dependency graph construction failed ({type(exc).__name__}: {exc})")
            graph = None
        analysis.graph = graph
        finished("graph")

    # ---- metrics ----
    if compute_metrics:
        # Baseline rows first: a symbol whose file had no syntax tree still deserves its
        # graph-derived coupling, and the merge only touches keys that already exist.
        _baseline_metrics(files, metrics)
        _merge_graph_coupling(metrics, graph, metrics_api, graph_api)
        analysis.metrics = metrics
        finished("metrics")

    # ---- tests ----
    if link_tests:
        links: list[TestLink] = []
        try:
            links = link_tests_to_targets(files)
        except Exception as exc:  # pragma: no cover - link_tests_to_targets is defensive
            logger.exception("test linking failed")
            _record(errors, f"test linking failed ({type(exc).__name__}: {exc})")
        analysis.test_links = links
        if graph_api is not None and graph is not None and links:
            try:
                added = graph_api.add_test_edges(graph, links)
                logger.debug("added %d test edge(s) to the graph", added)
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("adding test edges failed")
                _record(errors, f"adding test edges failed ({type(exc).__name__}: {exc})")
        finished("tests")

    # ---- cycles ----
    if graph_api is not None:
        if graph is not None:
            try:
                analysis.cycles = graph_api.find_cycles(graph, limit=DEFAULT_CYCLE_LIMIT)
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("cycle detection failed")
                _record(errors, f"cycle detection failed ({type(exc).__name__}: {exc})")
        finished("cycles")

    # ---- stats ----
    if graph is not None:
        resolved_edges, unresolved_edges = _edge_resolution_counts(graph)
        relationships = graph.edge_count
    else:
        resolved_edges = resolver_stats.resolved + internal_imports
        unresolved_edges = resolver_stats.unresolved
        relationships = resolved_edges + unresolved_edges

    analysis.stats = IndexStats(
        files_parsed=len(files),
        files_skipped=discovery.skipped + unparseable,
        symbols=sum(len(parsed.symbols) for parsed in files),
        relationships=relationships,
        resolved_edges=resolved_edges,
        unresolved_edges=unresolved_edges,
        parse_errors=sum(len(parsed.parse_errors) for parsed in files),
        duration_ms=_elapsed_ms(started),
    )

    logger.info(
        "analysed %s: %d file(s), %d symbol(s), %d relationship(s), "
        "call resolution %.1f%%, %d error(s) in %dms",
        root_path,
        analysis.stats.files_parsed,
        analysis.stats.symbols,
        analysis.stats.relationships,
        resolver_stats.resolution_rate * 100.0,
        len(errors),
        analysis.stats.duration_ms,
    )
    return analysis


def _elapsed_ms(started: float) -> int:
    """Return the milliseconds elapsed since ``started`` (a ``perf_counter`` reading)."""
    return max(0, int((time.perf_counter() - started) * 1000))


# ---------------------------------------------------------------------------
# Incremental (pull-request) analysis
# ---------------------------------------------------------------------------


def analyze_changed(
    root: Path,
    base_files: Mapping[str, ParsedFile],
    diff_result: DiffResult,
    *,
    limits: RepoLimits | None = None,
    detect_endpoints: bool = True,
    include_unchanged: bool = False,
    detect_moves: bool = True,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> tuple[dict[str, ParsedFile], list[SymbolChange]]:
    """Re-parse only what a diff touched and classify the declaration-level changes.

    This is the pull-request path. A PR usually changes a handful of files out of
    thousands, so the base revision's parses are reused verbatim and only the changed head
    files are read from disk again.

    Args:
        root: Checkout of the **head** revision. Only files inside it are read.
        base_files: Base-revision parses keyed by repository-relative POSIX path, as
            produced by :func:`analyze_repository` (``{f.path: f for f in analysis.files}``).
            It is never mutated.
        diff_result: The diff between base and head. Deleted files are dropped from the
            result, renames are followed (the old path is removed, the new one parsed).
        limits: Per-file safety ceilings; a file above
            :attr:`RepoLimits.max_file_size_bytes`, or one that does not resolve inside
            ``root``, is skipped with a warning.
        detect_endpoints: Run endpoint detection on the re-parsed files.
        include_unchanged: Keep ``unchanged`` entries in the returned changes.
        detect_moves: Collapse a removed/added pair with an identical body fingerprint
            into a single ``moved`` change instead of reporting a false breaking removal.
        max_workers: Size of the parse thread pool.

    Returns:
        ``(head_files, changes)`` — the head revision's complete parse map (reused base
        entries plus freshly parsed ones) and the :class:`SymbolChange` list from
        :func:`codelens_analyzer.git.diff.diff_symbols`.
    """
    root_path = Path(root)
    resolved_limits = limits if limits is not None else DEFAULT_LIMITS
    head_files: dict[str, ParsedFile] = dict(base_files)

    tasks: list[_ParseTask] = []
    for file_diff in diff_result.files:
        old_path = normalize_path(file_diff.old_path or "")
        new_path = normalize_path(file_diff.path)
        if old_path and old_path != new_path:
            head_files.pop(old_path, None)
        if file_diff.change_type == "deleted":
            head_files.pop(new_path, None)
            continue
        if file_diff.is_binary or not new_path:
            continue

        language = detect_language(new_path)
        if language not in PARSEABLE_LANGUAGES or get_parser(language) is None:
            continue

        absolute = root_path / new_path
        try:
            check_file(absolute, resolved_limits, root=root_path)
        except SecurityLimitError as exc:
            logger.warning("skipping changed file %s: %s", new_path, exc)
            head_files.pop(new_path, None)
            continue
        tasks.append(_ParseTask(path=new_path, absolute_path=str(absolute), language=language))

    results = _parse_all(
        tasks, compute_metrics=False, keep_source=detect_endpoints, max_workers=max_workers
    )
    for result in results:
        if result.error is not None:
            logger.warning("%s", result.error)
        if result.parsed is None:
            head_files.pop(result.path, None)
            continue
        if detect_endpoints:
            try:
                result.parsed.endpoints = detect_file_endpoints(result.parsed, result.source)
            except Exception:  # pragma: no cover - detect_endpoints is defensive
                logger.exception("endpoint detection failed for %s", result.path)
        head_files[result.parsed.path] = result.parsed

    try:
        changes = diff_symbols(
            dict(base_files),
            head_files,
            diff_result,
            include_unchanged=include_unchanged,
            detect_moves=detect_moves,
        )
    except Exception as exc:
        logger.exception(
            "symbol diff failed for %s..%s", diff_result.base_sha, diff_result.head_sha
        )
        logger.warning("returning head parses without symbol changes (%s)", exc)
        changes = []

    logger.info(
        "incremental analysis of %s: %d file(s) re-parsed, %d symbol change(s)",
        root_path,
        len(results),
        len(changes),
    )
    return head_files, changes


# ---------------------------------------------------------------------------
# Passthrough helpers
# ---------------------------------------------------------------------------


def graph_from_analysis(analysis: RepositoryAnalysis) -> DependencyGraph:
    """Return the analysis's dependency graph, building one if it has none.

    Args:
        analysis: A result from :func:`analyze_repository`. When it was produced with
            ``build_graph=False`` the graph is built here from ``analysis.files`` (and its
            test links re-applied), so a caller that needs a graph never has to re-run the
            whole pipeline.

    Returns:
        The :class:`~codelens_analyzer.graph.model.DependencyGraph`.

    Raises:
        RuntimeError: The graph subpackage could not be imported, so no graph of any kind
            can be produced. This is the one failure this facade cannot degrade around;
            check ``analysis.graph is None`` first if you would rather skip than fail.
    """
    if analysis.graph is not None:
        return analysis.graph

    graph_api = _graph_api()
    if graph_api is None:  # pragma: no cover - only on a broken install
        raise RuntimeError(
            "codelens_analyzer.graph is unavailable; cannot build a dependency graph"
        )

    graph = graph_api.build_graph(analysis.files)
    graph_api.annotate_metrics(graph)
    if analysis.test_links:
        graph_api.add_test_edges(graph, analysis.test_links)
    analysis.graph = graph
    return graph


def chunk_repository(
    analysis: RepositoryAnalysis,
    source_lookup: Callable[[str], str | None],
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap_lines: int = 0,
    include_context_header: bool = True,
) -> list[CodeChunk]:
    """Turn an analysis into embeddable chunks for semantic code search.

    A thin passthrough to :func:`codelens_analyzer.embeddings.chunking.chunk_symbols`, so
    the backend has one import site for the whole analyzer.

    Args:
        analysis: A result from :func:`analyze_repository`.
        source_lookup: Maps a repository-relative POSIX path to that file's decoded text,
            returning ``None`` when it cannot be read. Injected rather than read from disk
            so the caller can serve content out of git, a cache or a fixture.
        max_chars: Character budget for one chunk (roughly ``max_chars / 4`` tokens).
        overlap_lines: Lines repeated between adjacent parts of a split symbol.
        include_context_header: Emit the synthetic retrieval preamble on each chunk.

    Returns:
        Every chunk, grouped by file and ordered by start line within a file.
    """
    return chunk_symbols(
        analysis.files,
        source_lookup,
        max_chars=max_chars,
        overlap_lines=overlap_lines,
        include_context_header=include_context_header,
    )
