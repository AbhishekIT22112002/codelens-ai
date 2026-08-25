from __future__ import annotations

# Orchestration for the six external analysis tools CodeLens shells out to.
#
# The adapters know how to run one tool safely. This module knows how to run *all* of them
# inside a pull-request budget, and it is the only place that decides:
#
#   * **which** tools are worth starting — a TypeScript-only pull request should never pay
#     for mypy, and a dependency audit is only interesting when a dependency declaration
#     actually moved (each adapter's `matches_paths` owns that opinion, not this module);
#   * **how long** each one may take — the tools are independent, so they run in a thread
#     pool, but a global deadline is shared across them. `ALL_TOOLS` is ordered fastest and
#     highest-signal first precisely so that a tight deadline spends what is left on ruff
#     rather than on semgrep;
#   * **what the caller sees** — one de-duplicated, severity-sorted finding list plus a
#     full accounting of every tool in `ALL_TOOLS`. Nothing vanishes silently: a tool is
#     either in `tools_run` or in `skipped` with a human-readable reason, which is what
#     ends up in `pr_analyses.signals["tools_skipped"]` (contract section 15).
#
# Nothing here raises. A missing binary, a repository the tool refuses, a blown deadline
# and an outright crash in an adapter are all just differently-shaped `ToolRun`s, because a
# pull-request analysis that fails because one linter is unhappy is worse than useless.
#
# `run_tools_on_diff` is the entry point the PR pipeline uses: it scans only the changed
# files and then drops every finding that does not sit on a line the diff touched. A
# repository with four thousand pre-existing lint violations must produce zero noise.
import logging
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..languages import detect_language, normalize_path
from ..models import DiffResult
from .base import StaticTool, ToolFinding, ToolRun
from .eslint_tool import EslintTool
from .mypy_tool import MypyTool
from .normalizer import (
    changed_lines_from_diff,
    dedupe,
    filter_to_changed_lines,
    sort_findings,
    summarize,
)
from .npm_audit_tool import NpmAuditTool
from .pip_audit_tool import PipAuditTool
from .ruff_tool import RuffTool
from .semgrep_tool import SemgrepTool

logger = logging.getLogger(__name__)

# Keep sorted (constants, classes, then functions) — ruff RUF022 enforces this.
__all__ = [
    "ALL_TOOLS",
    "DEADLINE_EXCEEDED",
    "DEFAULT_DIFF_CONTEXT",
    "DEFAULT_MAX_WORKERS",
    "StaticAnalysisResult",
    "available_tools",
    "languages_in_paths",
    "run_tools",
    "run_tools_on_diff",
    "tool_versions",
]

#: Every adapter, ordered *fastest and highest-signal first*. The thread pool submits in
#: this order, so when the deadline is tight the tools that pay for themselves start first
#: and the expensive ones are the ones that get skipped.
ALL_TOOLS: tuple[type[StaticTool], ...] = (
    RuffTool,
    MypyTool,
    EslintTool,
    SemgrepTool,
    NpmAuditTool,
    PipAuditTool,
)

#: ``skipped_reason`` recorded for a tool that never got to start.
DEADLINE_EXCEEDED = "deadline exceeded"

#: Lines of slack around a changed region in :func:`run_tools_on_diff`.
DEFAULT_DIFF_CONTEXT = 3

#: Threads used to run independent tools. Four is a deliberate ceiling: each tool spawns a
#: subprocess that is itself happy to use several cores.
DEFAULT_MAX_WORKERS = 4

#: A tool handed less than this many seconds cannot even start a subprocess usefully, so it
#: is skipped instead. Matches the per-batch guard in :meth:`StaticTool.run`.
_MIN_TOOL_BUDGET_SECONDS = 0.5

#: Position of each tool in :data:`ALL_TOOLS`, so results are ordered deterministically no
#: matter which thread finished first.
_TOOL_ORDER: dict[str, int] = {cls.name: index for index, cls in enumerate(ALL_TOOLS)}


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class StaticAnalysisResult:
    """Everything one static-analysis pass produced.

    Attributes:
        findings: De-duplicated findings from every tool that ran, in reviewer reading
            order (descending severity, then path, then line).
        runs: One :class:`~codelens_analyzer.static_analysis.base.ToolRun` per tool in
            :data:`ALL_TOOLS`, in :data:`ALL_TOOLS` order — including the tools that were
            never started, so an audit can always account for all six.
        skipped: Tool name -> why it produced no verdict. This is the mapping stored in
            ``pr_analyses.signals["tools_skipped"]``.
        duration_ms: Wall-clock duration of the whole pass.
        tools_run: Names of the tools that actually reached a verdict (a tool that ran and
            then failed is listed here, with its error on its :class:`ToolRun`).
    """

    findings: list[ToolFinding] = field(default_factory=list)
    runs: list[ToolRun] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)
    duration_ms: int = 0
    tools_run: list[str] = field(default_factory=list)

    @property
    def failures(self) -> dict[str, str]:
        """Tool name -> execution error, for the tools that ran but misbehaved."""
        return {run.tool: run.error for run in self.runs if run.error}

    def findings_for(self, path: str) -> list[ToolFinding]:
        """Return the findings reported against ``path`` (repository-relative)."""
        wanted = normalize_path(path)
        return [finding for finding in self.findings if finding.path == wanted]

    def summary(self) -> dict[str, Any]:
        """Return the counts stored in ``pr_analyses.signals["static_analysis"]``.

        Built on :func:`~codelens_analyzer.static_analysis.normalizer.summarize`, with the
        orchestration facts (what ran, what did not, how long it took) added on top.
        """
        data = summarize(self.findings)
        data["duration_ms"] = self.duration_ms
        data["tools_run"] = list(self.tools_run)
        data["tools_skipped"] = dict(self.skipped)
        data["tools_failed"] = self.failures
        return data

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation, suitable for a JSONB column."""
        return {
            "findings": [finding.to_dict() for finding in self.findings],
            "runs": [run.to_dict() for run in self.runs],
            "skipped": dict(self.skipped),
            "duration_ms": self.duration_ms,
            "tools_run": list(self.tools_run),
            "summary": self.summary(),
        }


# ---------------------------------------------------------------------------
# Tool inventory
# ---------------------------------------------------------------------------


def _instantiate(cls: type[StaticTool]) -> StaticTool | None:
    """Construct one adapter, returning ``None`` when its constructor misbehaves."""
    try:
        return cls()
    except Exception:  # an adapter bug must not take down the whole pass
        logger.exception("could not construct static tool %s", cls.name)
        return None


def available_tools() -> list[StaticTool]:
    """Return a fresh instance of every tool that can actually be executed here.

    Availability is a filesystem probe (``PATH`` lookup plus ``importlib.util.find_spec``),
    never a subprocess, so this is cheap enough to call per analysis. A missing tool is a
    normal state, not an error (contract section 15).
    """
    ready: list[StaticTool] = []
    for cls in ALL_TOOLS:
        tool = _instantiate(cls)
        if tool is None:
            continue
        try:
            if tool.is_available():
                ready.append(tool)
        except Exception:  # pragma: no cover - defensive
            logger.exception("availability probe for %s failed", cls.name)
    return ready


def tool_versions() -> dict[str, str | None]:
    """Return ``{tool name: version string or None}`` for the diagnostics endpoint.

    Each entry costs one ``--version`` subprocess in the same sandbox a real analysis uses;
    an unavailable or uncooperative tool reports ``None`` rather than raising.
    """
    versions: dict[str, str | None] = {}
    for cls in ALL_TOOLS:
        tool = _instantiate(cls)
        if tool is None:
            versions[cls.name] = None
            continue
        try:
            versions[tool.name] = tool.version()
        except Exception:  # pragma: no cover - defensive
            logger.exception("version probe for %s failed", cls.name)
            versions[tool.name] = None
    return versions


def languages_in_paths(paths: Iterable[str]) -> frozenset[str]:
    """Return the analyzer language values present in ``paths``.

    ``"unknown"`` is dropped, so a changed set of only ``requirements.txt`` and
    ``README.md`` yields an empty set. Used to answer "is this tool worth starting?" and
    exposed because the backend's ``run_static_analysis`` needs the same answer.
    """
    found = {detect_language(normalize_path(path)) for path in paths if path}
    found.discard("unknown")
    return frozenset(found)


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def _normalize_tool_name(name: str) -> str:
    """Fold a caller-supplied tool name onto its canonical form.

    ``"NPM_Audit"``, ``"npm-audit"`` and ``"npm audit"`` all name the same adapter; the
    canonical form is the adapter's own :attr:`StaticTool.name`.
    """
    return name.strip().lower().replace("_", "-").replace(" ", "-")


def _relevance_skip(
    tool: StaticTool,
    paths: Sequence[str] | None,
    languages: frozenset[str] | None,
) -> str | None:
    """Return why ``tool`` is not worth starting for this input, or ``None``.

    Two independent questions, in order of authority:

    1. the caller's explicit ``languages`` set — a tool that speaks none of them has
       nothing to say;
    2. the adapter's own :meth:`StaticTool.matches_paths` — which for the dependency
       auditors is deliberately narrower than their :attr:`StaticTool.languages` (a changed
       ``.ts`` file is not a reason to audit a lockfile).
    """
    if languages is not None and tool.languages and languages.isdisjoint(tool.languages):
        supported = ", ".join(sorted(tool.languages))
        return f"no {supported} files in the analysed set"
    if paths is not None:
        try:
            relevant = tool.matches_paths(paths)
        except Exception:  # pragma: no cover - defensive
            logger.exception("%s: matches_paths failed; running it anyway", tool.name)
            return None
        if not relevant:
            return "no relevant files in the changed set"
    return None


def _plan(
    paths: Sequence[str] | None,
    languages: Iterable[str] | None,
    tools: Sequence[str] | None,
) -> tuple[list[StaticTool], list[ToolRun]]:
    """Decide which tools to start.

    Returns:
        ``(selected, skipped_runs)`` — the instances to run, and a pre-filled
        :class:`ToolRun` for every tool that was ruled out before any subprocess started.
        Together they always cover the whole of :data:`ALL_TOOLS`.
    """
    wanted: set[str] | None = None
    if tools is not None:
        wanted = {_normalize_tool_name(name) for name in tools if name}
    explicit_languages = frozenset(languages) if languages is not None else None

    selected: list[StaticTool] = []
    skipped_runs: list[ToolRun] = []
    for cls in ALL_TOOLS:
        if wanted is not None and _normalize_tool_name(cls.name) not in wanted:
            skipped_runs.append(
                ToolRun(tool=cls.name, skipped_reason="not requested by the caller")
            )
            continue
        tool = _instantiate(cls)
        if tool is None:
            skipped_runs.append(
                ToolRun(
                    tool=cls.name,
                    available=False,
                    skipped_reason="the adapter could not be constructed",
                )
            )
            continue
        reason = _relevance_skip(tool, paths, explicit_languages)
        if reason is not None:
            logger.debug("%s not started: %s", tool.name, reason)
            skipped_runs.append(ToolRun(tool=tool.name, skipped_reason=reason))
            continue
        selected.append(tool)
    return selected, skipped_runs


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _budget(timeout: float | None, deadline_at: float | None) -> float | None:
    """Return the seconds a tool starting *now* may use, or ``None`` for its own default.

    The per-tool ``timeout`` and whatever is left of the global deadline are both ceilings,
    so the tighter one wins. A tool that starts late therefore gets the time actually left,
    not a fresh full budget.
    """
    if deadline_at is None:
        return timeout
    remaining = deadline_at - time.monotonic()
    return remaining if timeout is None else min(float(timeout), remaining)


def _run_one(
    tool: StaticTool,
    root: Path,
    paths: Sequence[str] | None,
    timeout: float | None,
    deadline_at: float | None,
) -> ToolRun:
    """Run one tool, turning anything it does wrong into a recorded :class:`ToolRun`."""
    started = time.monotonic()
    budget = _budget(timeout, deadline_at)
    if budget is not None and budget <= _MIN_TOOL_BUDGET_SECONDS:
        logger.debug("%s not started: %s", tool.name, DEADLINE_EXCEEDED)
        return ToolRun(tool=tool.name, skipped_reason=DEADLINE_EXCEEDED)

    try:
        run = tool.run(root, paths, timeout=budget)
    except Exception as exc:  # an adapter bug must not fail the pull-request analysis
        logger.exception("static tool %s raised", tool.name)
        return ToolRun(
            tool=tool.name,
            duration_ms=int((time.monotonic() - started) * 1000),
            error=f"{type(exc).__name__}: {exc}",
        )

    if not isinstance(run, ToolRun):  # pragma: no cover - defensive
        logger.error("static tool %s returned %r, not a ToolRun", tool.name, type(run))
        return ToolRun(
            tool=tool.name,
            duration_ms=int((time.monotonic() - started) * 1000),
            error="the adapter did not return a ToolRun",
        )
    if not run.tool:
        run.tool = tool.name
    return run


def _execute(
    selected: Sequence[StaticTool],
    root: Path,
    paths: Sequence[str] | None,
    timeout: float | None,
    deadline_at: float | None,
    max_workers: int,
) -> list[ToolRun]:
    """Run every selected tool, in parallel when there is more than one.

    The tools are independent — separate subprocesses, separate caches outside the clone —
    so a thread pool is safe, and each thread spends nearly all of its time blocked on
    ``communicate()``. A single tool is run inline so the common one-tool case pays no
    thread-pool cost and keeps its traceback intact.
    """
    if not selected:
        return []
    if len(selected) == 1:
        return [_run_one(selected[0], root, paths, timeout, deadline_at)]

    workers = max(1, min(int(max_workers) if max_workers else 1, len(selected)))
    runs: list[ToolRun] = []
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="codelens-static") as pool:
        submitted: list[tuple[StaticTool, Future[ToolRun]]] = [
            (tool, pool.submit(_run_one, tool, root, paths, timeout, deadline_at))
            for tool in selected
        ]
        for tool, future in submitted:
            try:
                runs.append(future.result())
            except Exception as exc:  # pragma: no cover - _run_one already catches
                logger.exception("static tool %s crashed in its worker", tool.name)
                runs.append(ToolRun(tool=tool.name, error=f"{type(exc).__name__}: {exc}"))
    return runs


def _assemble(runs: list[ToolRun], started: float) -> StaticAnalysisResult:
    """Fold the per-tool runs into one :class:`StaticAnalysisResult`."""
    runs.sort(key=lambda run: (_TOOL_ORDER.get(run.tool, len(ALL_TOOLS)), run.tool))

    collected: list[ToolFinding] = []
    skipped: dict[str, str] = {}
    tools_run: list[str] = []
    for run in runs:
        if run.skipped:
            skipped[run.tool] = run.skipped_reason or "unavailable"
            continue
        tools_run.append(run.tool)
        collected.extend(run.findings)

    findings = sort_findings(dedupe(collected))
    result = StaticAnalysisResult(
        findings=findings,
        runs=runs,
        skipped=skipped,
        duration_ms=int((time.monotonic() - started) * 1000),
        tools_run=tools_run,
    )
    logger.info(
        "static analysis: %d finding(s) from %s in %dms (skipped: %s)",
        len(findings),
        ", ".join(tools_run) or "no tool",
        result.duration_ms,
        ", ".join(f"{name} ({reason})" for name, reason in skipped.items()) or "none",
    )
    return result


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------


def run_tools(
    root: Path,
    paths: Sequence[str] | None = None,
    *,
    languages: Iterable[str] | None = None,
    tools: Sequence[str] | None = None,
    timeout: float | None = None,
    max_workers: int = DEFAULT_MAX_WORKERS,
    deadline: float | None = None,
) -> StaticAnalysisResult:
    """Run the relevant static-analysis tools over ``root`` and merge their findings.

    Args:
        root: Repository root (a clone directory). A path that is not a directory is
            reported per tool rather than raised.
        paths: Repository-relative POSIX paths to restrict the scan to — normally a pull
            request's changed files. ``None`` scans the whole repository.
        languages: Analyzer language values known to be present. When given, a tool that
            speaks none of them is skipped without being started. When omitted, relevance
            is decided by each adapter's :meth:`StaticTool.matches_paths` instead.
        tools: Tool names to restrict the run to (``["ruff", "mypy"]``). Names are matched
            case- and separator-insensitively; every other tool is recorded as skipped.
        timeout: Wall-clock budget in seconds for **each** tool. ``None`` uses each
            adapter's own :attr:`StaticTool.default_timeout`.
        max_workers: Maximum tools running concurrently.
        deadline: Wall-clock budget in seconds for the **whole** call, measured from now.
            Every tool is given only the time actually left when it starts, and a tool that
            never gets to start is recorded with ``skipped_reason=`` :data:`DEADLINE_EXCEEDED`.
            A caller holding an absolute ``time.monotonic()`` instant should pass
            ``instant - time.monotonic()``.

    Returns:
        A :class:`StaticAnalysisResult` whose ``runs`` cover every tool in
        :data:`ALL_TOOLS`. This function never raises: a missing binary, a refused
        repository, an exhausted deadline and a crashing adapter are all recorded on the
        result so one broken tool cannot fail a pull-request analysis.
    """
    started = time.monotonic()
    root_path = Path(root)
    deadline_at = started + float(deadline) if deadline is not None else None

    selected, runs = _plan(paths, languages, tools)
    if selected:
        runs.extend(_execute(selected, root_path, paths, timeout, deadline_at, max_workers))
    return _assemble(runs, started)


def run_tools_on_diff(
    root: Path,
    diff: DiffResult,
    *,
    context: int = DEFAULT_DIFF_CONTEXT,
    languages: Iterable[str] | None = None,
    tools: Sequence[str] | None = None,
    timeout: float | None = None,
    max_workers: int = DEFAULT_MAX_WORKERS,
    deadline: float | None = None,
) -> StaticAnalysisResult:
    """Analyse only what a pull request changed, and report only what it touched.

    This is the path the pull-request pipeline uses. It differs from :func:`run_tools` in
    two ways that together decide whether CodeLens is usable on a real codebase:

    * only the diff's non-deleted files are handed to the tools, so a 40-file pull request
      in a 4 000-file repository costs 40 files of analysis; and
    * every finding that does not land within ``context`` lines of a line the diff added is
      dropped, so pre-existing violations produce no review comments.

    Args:
        root: Repository root, checked out at the diff's head revision.
        diff: The diff to scope to (see :class:`~codelens_analyzer.models.DiffResult`).
        context: Lines of slack around each changed region. Three lines catches the common
            case where an edit on line 40 breaks the signature on line 38.
        languages: See :func:`run_tools`.
        tools: See :func:`run_tools`.
        timeout: See :func:`run_tools`.
        max_workers: See :func:`run_tools`.
        deadline: See :func:`run_tools`.

    Returns:
        A :class:`StaticAnalysisResult` whose findings are all on changed lines. A diff
        that touches no analysable file yields an empty result with every tool skipped,
        without starting a single subprocess.
    """
    started = time.monotonic()
    try:
        changed = changed_lines_from_diff(diff)
    except (AttributeError, TypeError) as exc:
        logger.warning("could not read the diff (%s); scanning nothing", exc)
        changed = {}

    if not changed:
        reason = "the diff touches no analysable file"
        runs = [ToolRun(tool=cls.name, skipped_reason=reason) for cls in ALL_TOOLS]
        return StaticAnalysisResult(
            runs=runs,
            skipped={cls.name: reason for cls in ALL_TOOLS},
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    result = run_tools(
        root,
        sorted(changed),
        languages=languages,
        tools=tools,
        timeout=timeout,
        max_workers=max_workers,
        deadline=deadline,
    )
    scoped = filter_to_changed_lines(result.findings, changed, context=context)
    dropped = len(result.findings) - len(scoped)
    if dropped:
        logger.debug("diff scoping dropped %d finding(s) outside the changed lines", dropped)
    result.findings = sort_findings(scoped)
    result.duration_ms = int((time.monotonic() - started) * 1000)
    return result
