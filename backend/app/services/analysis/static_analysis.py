"""Running the external analysis tools over a pull request, and keeping only what it touched.

The tools themselves live in ``codelens_analyzer.static_analysis`` -- sandboxed
subprocesses with no network, a bounded environment, per-tool timeouts and a hard cap on
output. **They never execute repository code** (ADR-0013): ruff, mypy, eslint and semgrep
read source, and ``npm audit`` / ``pip audit`` read a lockfile. Nothing here runs an install
script, a build step or a test.

This module supplies the three things the analyzer cannot know on its own:

**Scope.** Tools are pointed at the pull request's changed paths, not the repository. A
40-file pull request in a 4 000-file repository costs 40 files of analysis.

**Relevance.** A mature repository has thousands of pre-existing violations; commenting on
any of them would bury the three the pull request actually introduced. Every line-level
finding must land within :data:`DIFF_CONTEXT` lines of a line the diff *added*, or it is
dropped (ADR-0009).

**Accounting.** A tool that is not installed is a normal state, not an error
(build-contract section 15). Which tools ran, which were skipped and *why* is carried on the
result and stored in ``pr_analyses.signals["tools_skipped"]``, so an operator can tell "no
type errors" from "mypy is not installed in this image".

Security findings are deliberately **not** turned into ``FindingCreate`` here. They are the
one category whose prose matters, and
:func:`app.services.risk.rules.security_findings_from_tools` renders them with the diff
context and the evidence a reviewer needs. Pass ``exclude_categories=frozenset()`` to
override that when calling this module on its own.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.core.config import settings
from app.core.logging import get_logger
from app.models.enums import FindingCategory, FindingSource, Severity
from app.schemas.finding import FindingCreate
from app.services.analysis.signals import SECURITY_CATEGORIES
from app.services.risk.rules import FindingScope, dedupe_key
from codelens_analyzer.static_analysis.base import ToolFinding
from codelens_analyzer.static_analysis.normalizer import (
    filter_to_changed_lines,
    normalize_message,
    sort_findings,
    summarize,
)
from codelens_analyzer.static_analysis.runner import languages_in_paths, run_tools

if TYPE_CHECKING:  # pragma: no cover - typing only, never imported at runtime
    from codelens_analyzer.static_analysis.runner import (
        StaticAnalysisResult as ToolRunResult,
    )

__all__ = [
    "DIFF_CONTEXT",
    "MAX_TITLE_LENGTH",
    "TOOL_CONFIDENCE",
    "StaticAnalysisResult",
    "run_static_analysis",
    "to_finding_create",
]

logger = get_logger(__name__)

#: Lines of slack around each changed region. Three catches the common case where an edit
#: on line 40 breaks the signature on line 38.
DIFF_CONTEXT = 3

#: ``findings.title`` is capped at 300 characters by the schema; leave room for the rule id.
MAX_TITLE_LENGTH = 280

#: How much to trust each tool, mirroring ``app.services.risk.rules``. A lockfile advisory
#: is a fact; a heuristic lint rule is an opinion. The confidence gate in ADR-0009 is what
#: decides whether a finding reaches GitHub, so these numbers are load-bearing.
TOOL_CONFIDENCE: dict[str, float] = {
    "npm-audit": 0.95,
    "pip-audit": 0.95,
    "semgrep": 0.85,
    "ruff": 0.90,
    "mypy": 0.85,
    "eslint": 0.85,
}

#: Confidence used for a tool with no entry above.
_DEFAULT_CONFIDENCE = 0.80

#: Categories left to ``app.services.risk.rules.security_findings_from_tools``, which
#: renders them with better prose and its own diff filtering.
_DEFAULT_EXCLUDED_CATEGORIES = SECURITY_CATEGORIES


# ======================================================================================
# Result
# ======================================================================================


@dataclass(slots=True)
class StaticAnalysisResult:
    """Everything one static-analysis pass over a pull request produced.

    Attributes:
        tool_findings: Every normalised finding that survived the diff filter, in reviewer
            reading order. This is what the signals bundle counts and what
            ``security_findings_from_tools`` re-reads.
        findings: The subset projected onto :class:`~app.schemas.finding.FindingCreate`,
            ready to persist -- security categories excluded by default (see the module
            docstring).
        tools_run: Names of the tools that reached a verdict.
        tools_skipped: Tool name -> why it produced no verdict. Stored verbatim in
            ``pr_analyses.signals["tools_skipped"]`` (build-contract section 15).
        tools_failed: Tool name -> execution error, for tools that ran but misbehaved.
        duration_ms: Wall-clock duration of the whole pass.
        scanned_paths: How many repository-relative paths were handed to the tools.
        filtered_out: Findings dropped because they did not land on a changed line.
        available: False when no tool was available at all -- an image problem, not a clean
            repository, and worth saying out loud.
    """

    tool_findings: list[ToolFinding] = field(default_factory=list)
    findings: list[FindingCreate] = field(default_factory=list)
    tools_run: list[str] = field(default_factory=list)
    tools_skipped: dict[str, str] = field(default_factory=dict)
    tools_failed: dict[str, str] = field(default_factory=dict)
    duration_ms: int = 0
    scanned_paths: int = 0
    filtered_out: int = 0
    available: bool = True

    @property
    def security_findings(self) -> list[ToolFinding]:
        """The findings whose category counts towards the risk engine's security score."""
        return [item for item in self.tool_findings if item.category in SECURITY_CATEGORIES]

    def counts_by_severity(self) -> dict[str, int]:
        """Return ``severity -> count`` over the surviving findings."""
        counts: dict[str, int] = {}
        for finding in self.tool_findings:
            counts[finding.severity] = counts.get(finding.severity, 0) + 1
        return counts

    def summary(self) -> dict[str, Any]:
        """Return the payload stored in ``pr_analyses.signals["static_analysis"]``."""
        data = summarize(self.tool_findings)
        data.update(
            {
                "duration_ms": self.duration_ms,
                "tools_run": list(self.tools_run),
                "tools_skipped": dict(self.tools_skipped),
                "tools_failed": dict(self.tools_failed),
                "scanned_paths": self.scanned_paths,
                "filtered_out": self.filtered_out,
                "available": self.available,
            }
        )
        return data


# ======================================================================================
# Normalisation
# ======================================================================================


def _severity(finding: ToolFinding) -> Severity:
    """Coerce a tool severity onto :class:`~app.models.enums.Severity`."""
    try:
        return Severity(finding.severity)
    except ValueError:  # pragma: no cover - ToolFinding clamps this in __post_init__
        return Severity.MEDIUM


def _category(finding: ToolFinding) -> FindingCategory:
    """Coerce a tool category onto :class:`~app.models.enums.FindingCategory`."""
    try:
        return FindingCategory(finding.category)
    except ValueError:  # pragma: no cover - ToolFinding clamps this in __post_init__
        return FindingCategory.OTHER


def _title(finding: ToolFinding) -> str:
    """Build a one-line headline for a tool finding.

    ``"<rule id>: <first sentence of the message>"``, truncated to
    :data:`MAX_TITLE_LENGTH`. The rule id leads because it is what a developer searches
    for when they want to understand or silence the rule.
    """
    message = normalize_message(finding.message) or finding.rule_id or finding.tool
    headline = message.split(". ")[0].strip().rstrip(".")
    title = f"{finding.rule_id}: {headline}" if finding.rule_id else headline
    if len(title) > MAX_TITLE_LENGTH:
        title = title[: MAX_TITLE_LENGTH - 1].rstrip() + "…"
    return title or finding.tool


def to_finding_create(finding: ToolFinding, scope: FindingScope) -> FindingCreate:
    """Project one tool finding onto the persistable finding shape.

    ``dedupe_key`` uses the shared recipe from :func:`app.services.risk.rules.dedupe_key`
    (category, path, line bucketed by ten, normalised title), so a finding that drifts a
    few lines while the branch is rebased still recognises the review comment already
    posted for it, and so a tool finding and a rule finding about the same problem collapse
    instead of being reported twice.

    Args:
        finding: The normalised tool finding.
        scope: The ids every finding must carry.

    Returns:
        A validated :class:`~app.schemas.finding.FindingCreate`.
    """
    category = _category(finding)
    title = _title(finding)
    evidence = [f"{finding.location} - {finding.tool} reported {finding.rule_id or 'an issue'}"]
    if finding.url:
        evidence.append(finding.url)

    return FindingCreate(
        pr_analysis_id=scope.pr_analysis_id,
        pull_request_id=scope.pull_request_id,
        repository_id=scope.repository_id,
        file_path=finding.path,
        line=finding.line,
        end_line=finding.end_line,
        severity=_severity(finding),
        confidence=TOOL_CONFIDENCE.get(finding.tool, _DEFAULT_CONFIDENCE),
        category=category,
        source=FindingSource.STATIC_ANALYSIS,
        title=title,
        message=normalize_message(finding.message) or title,
        explanation=(
            f"Reported by {finding.tool}"
            + (f" ({finding.rule_id})" if finding.rule_id else "")
            + " on a line this pull request changed."
        ),
        evidence=evidence,
        suggested_action=None,
        rule_id=f"{finding.tool}:{finding.rule_id}" if finding.rule_id else finding.tool,
        dedupe_key=dedupe_key(category, finding.path, finding.line, title),
    )


# ======================================================================================
# Execution
# ======================================================================================


def _skipped_map(run_result: ToolRunResult) -> dict[str, str]:
    """Return ``tool -> reason`` for every tool that produced no verdict."""
    skipped = dict(run_result.skipped)
    for run in run_result.runs:
        if run.skipped and run.tool not in skipped:
            skipped[run.tool] = run.skipped_reason or "unavailable"
    return skipped


def run_static_analysis(
    root: Path | str,
    changed_paths: Sequence[str],
    *,
    changed_lines: Mapping[str, set[int]] | None = None,
    languages: Iterable[str] | None = None,
    timeout: float | None = None,
    context: int = DIFF_CONTEXT,
    scope: FindingScope | None = None,
    tools: Sequence[str] | None = None,
    exclude_categories: frozenset[str] = _DEFAULT_EXCLUDED_CATEGORIES,
    max_workers: int = 4,
) -> StaticAnalysisResult:
    """Run the relevant tools over a pull request's changed files and keep what it touched.

    Args:
        root: The repository checkout, at the head revision.
        changed_paths: Repository-relative POSIX paths the pull request touched. An empty
            list short-circuits: no tool is started and every one is recorded as skipped.
        changed_lines: ``path -> added line numbers``, from ``DiffAnalysis.changed_lines``.
            When omitted, findings are kept for every changed path regardless of line --
            useful for a whole-repository scan, wrong for a pull request.
        languages: Analyzer language values known to be present. Derived from
            ``changed_paths`` when omitted, so a tool that speaks none of them is never
            started.
        timeout: Per-tool wall-clock budget in seconds. Defaults to
            ``settings.static_analysis_timeout_seconds``, which is also used as the budget
            for the pass as a whole.
        context: Lines of slack around each changed region.
        scope: The ids to stamp on each :class:`FindingCreate`. Without it the result
            carries ``tool_findings`` only -- useful for diagnostics endpoints that want
            the raw verdicts without a pull request to attach them to.
        tools: Restrict the run to these tool names.
        exclude_categories: Categories left out of ``findings`` (but still present in
            ``tool_findings``). Defaults to the security categories, which
            ``app.services.risk.rules`` renders itself.
        max_workers: Maximum tools running concurrently.

    Returns:
        A :class:`StaticAnalysisResult`. **This function never raises**: a missing binary,
        a crashing adapter and an exhausted deadline are all recorded on the result, because
        one broken tool must not fail a pull-request analysis (build-contract section 15).
    """
    started = time.monotonic()
    paths = [str(path).strip() for path in changed_paths if str(path).strip()]
    budget = float(timeout if timeout is not None else settings.static_analysis_timeout_seconds)

    if not paths:
        logger.info("static_analysis.no_paths", root=str(root))
        return StaticAnalysisResult(
            tools_skipped={"*": "the pull request touches no analysable file"},
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    resolved_languages = (
        frozenset(languages) if languages is not None else languages_in_paths(paths)
    )
    try:
        run_result = run_tools(
            Path(root),
            paths,
            languages=resolved_languages or None,
            tools=tools,
            timeout=budget,
            max_workers=max_workers,
            deadline=budget,
        )
    except Exception:  # noqa: BLE001 - the runner is defensive, but a bug here must not
        # cost the whole analysis: static analysis is a NON-ESSENTIAL stage.
        logger.warning("static_analysis.runner_failed", root=str(root), exc_info=True)
        return StaticAnalysisResult(
            tools_skipped={"*": "the static-analysis runner failed"},
            duration_ms=int((time.monotonic() - started) * 1000),
            scanned_paths=len(paths),
            available=False,
        )

    produced = list(run_result.findings)
    if changed_lines:
        kept = filter_to_changed_lines(produced, changed_lines, context=context)
    else:
        wanted = set(paths)
        kept = [finding for finding in produced if finding.path in wanted]
    kept = sort_findings(kept)

    result = StaticAnalysisResult(
        tool_findings=kept,
        tools_run=list(run_result.tools_run),
        tools_skipped=_skipped_map(run_result),
        tools_failed=dict(run_result.failures),
        duration_ms=run_result.duration_ms or int((time.monotonic() - started) * 1000),
        scanned_paths=len(paths),
        filtered_out=max(len(produced) - len(kept), 0),
        available=bool(run_result.tools_run),
    )
    if scope is not None:
        result.findings = [
            to_finding_create(finding, scope)
            for finding in kept
            if finding.category not in exclude_categories
        ]

    logger.info(
        "static_analysis.completed",
        root=str(root),
        paths=len(paths),
        languages=sorted(resolved_languages),
        tools_run=result.tools_run,
        tools_skipped=sorted(result.tools_skipped),
        produced=len(produced),
        kept=len(kept),
        findings=len(result.findings),
        duration_ms=result.duration_ms,
    )
    return result
