"""Asking a model for findings, and refusing to believe most of what it says.

The model is not a source of facts (ADR-0008). It receives an evidence bundle that a
parser, a resolved dependency graph, real static-analysis output and real git history
produced, and its only job is to explain and prioritise it. So the interesting half of
this module is not the call — that is four lines through
:func:`~app.services.ai.llm.complete_json` — it is what happens to the answer afterwards.

Three checks, and a bin
-----------------------
Every returned finding is validated against the evidence it was given, in this order:

1. **File scope.** The referenced file must be one the pull request changed. A model that
   names a file outside the diff has left the evidence entirely.
2. **Line scope.** The line must fall inside that file's changed ranges (plus
   :data:`LINE_CONTEXT` lines of slack). A finding that misses is *demoted* to file level
   rather than dropped — the observation may still be right, it just cannot be pinned to
   a line, and ADR-0009's line filter downstream will decide whether it can be commented
   on inline.
3. **Evidence.** Every string in ``evidence`` must correspond to a line the prompt
   actually contained. This is the check that catches the invented caller, which is the
   single most damaging failure this product can have: a confidently wrong "and
   ``FinalizeVoyage`` still uses the old signature" costs the reviewer's trust
   permanently, and no amount of hedging language buys it back.

Findings that fail are **dropped, never repaired**. Rewriting a model's claim to fit the
evidence produces a finding nobody wrote and nobody can defend. The drop rate is logged
on every call, because a rate that moves is the first sign that a prompt change, a model
upgrade or a context-budget tweak has quietly broken grounding.

Matching is normalised, not literal
-----------------------------------
Evidence strings are compared after whitespace collapsing and case folding, and a claim
counts as supported when it contains — or is contained by — a real evidence line of
meaningful length. That tolerates a model re-wrapping a long bullet without tolerating
invention: a fabricated caller shares no substring of any length with a bundle that never
mentioned it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from app.core.errors import ExternalServiceError
from app.core.logging import get_logger
from app.core.metrics import record_finding
from app.models.enums import FindingSource, FindingStatus
from app.schemas.finding import FindingCreate, LLMFinding, LLMFindingList
from app.services.ai.llm import complete_json
from app.services.ai.prompts import (
    build_findings_prompt,
    build_test_suggestion_prompt,
    render_evidence_block,
)
from app.services.risk.rules import LINE_CONTEXT, FindingScope, dedupe_key
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.ai.context import PromptContext
    from app.services.ai.llm import LLMProvider, LLMResponse

__all__ = [
    "MAX_SUGGESTED_TESTS",
    "MIN_EVIDENCE_MATCH_CHARS",
    "SUGGESTED_TESTS_SCHEMA",
    "generate_findings",
    "generate_suggested_tests",
    "llm_findings_to_create",
]

logger = get_logger(__name__)

#: Shortest overlap accepted as "this claim quotes that evidence line". Below this a
#: substring match is a coincidence — every bundle contains the word "python".
MIN_EVIDENCE_MATCH_CHARS: Final[int] = 24

#: Test suggestions kept from one call. The prompt asks for at most five; this is the
#: hard cap applied to whatever comes back.
MAX_SUGGESTED_TESTS: Final[int] = 5

#: Schema for :func:`generate_suggested_tests`. Kept minimal and strict-mode safe: an
#: object (bare arrays are rejected by strict structured output), no extra properties,
#: and no ``maxItems``, which some providers refuse. The property is called ``tests`` so
#: that :class:`~app.services.ai.llm.MockLLMProvider` recognises it and fills it from the
#: evidence rather than emitting an empty list offline.
SUGGESTED_TESTS_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "title": "SuggestedTests",
    "properties": {
        "tests": {
            "type": "array",
            "items": {"type": "string"},
            "description": "One test suggestion per entry, naming the symbol it covers.",
        }
    },
    "required": ["tests"],
    "additionalProperties": False,
}


# ======================================================================== generation ===


def generate_findings(
    provider: LLMProvider,
    context: PromptContext,
    *,
    changed_files: Iterable[str] | None = None,
    changed_lines: Mapping[str, Iterable[int]] | None = None,
    line_context: int = LINE_CONTEXT,
    require_all_evidence: bool = True,
    max_tokens: int | None = None,
) -> tuple[list[LLMFinding], LLMResponse]:
    """Ask the model for findings and return only the ones the evidence supports.

    Args:
        provider: The LLM provider to call.
        context: The pull-request context from
            :meth:`~app.services.ai.context.ContextBuilder.build_pr_context`. Its private
            ``_scope`` entry supplies the changed files and line ranges.
        changed_files: Override for the changed-file set; ``None`` reads ``context``.
        changed_lines: Override for ``path -> added line numbers``; ``None`` reads
            ``context``.
        line_context: Slack around a changed line within which a finding is still
            considered on the diff. Matches ADR-0009's line filter.
        require_all_evidence: When ``True`` (the default, and the ADR-0009 reading) a
            finding is dropped unless *every* evidence string is supported. Set ``False``
            to accept a finding whose evidence is only partly traceable — useful when
            evaluating a new model, not in production.
        max_tokens: Output cap; ``None`` uses ``settings.llm_max_tokens``.

    Returns:
        ``(findings, response)`` — the surviving findings and the raw
        :class:`~app.services.ai.llm.LLMResponse`, whose ``provider`` field reveals a
        mock fallback and whose token counts belong on ``pr_analyses``.

    Raises:
        ExternalServiceError: The provider could not be made to emit schema-valid JSON.
            Callers treat this as "no LLM findings", not as a failed analysis — the
            deterministic rules have already produced the review.
    """
    messages = build_findings_prompt(context)
    payload, response = complete_json(
        provider,
        messages,
        LLMFindingList.json_schema(),
        max_tokens=max_tokens,
    )

    try:
        parsed = LLMFindingList.model_validate(payload)
    except Exception as exc:  # noqa: BLE001 - the schema passed; the model did not
        raise ExternalServiceError(
            "The LLM returned findings that could not be parsed.",
            service=getattr(provider, "name", "llm"),
            details={"error": redact_secrets(str(exc))[:300]},
        ) from exc

    scope = _scope_of(context, changed_files, changed_lines)
    evidence_index = _evidence_index(context)

    kept: list[LLMFinding] = []
    demoted = 0
    reasons: dict[str, int] = {}
    for finding in parsed.findings:
        verdict, adjusted = _validate(
            finding,
            files=scope.files,
            lines=scope.lines,
            line_context=line_context,
            evidence_index=evidence_index,
            require_all_evidence=require_all_evidence,
        )
        if verdict is not None:
            reasons[verdict] = reasons.get(verdict, 0) + 1
            logger.debug(
                "findings.dropped",
                reason=verdict,
                file=finding.file,
                line=finding.line,
                title=finding.title[:120],
            )
            continue
        if adjusted.line is None and finding.line is not None:
            demoted += 1
        kept.append(adjusted)
        record_finding(adjusted.severity.value, FindingSource.LLM.value)

    proposed = len(parsed.findings)
    dropped = proposed - len(kept)
    logger.info(
        "findings.generated",
        provider=response.provider,
        model=response.model,
        proposed=proposed,
        kept=len(kept),
        dropped=dropped,
        demoted_to_file_level=demoted,
        drop_rate=round(dropped / proposed, 3) if proposed else 0.0,
        drop_reasons=reasons,
        tokens_in=response.tokens_in,
        tokens_out=response.tokens_out,
    )
    return kept, response


def generate_suggested_tests(
    provider: LLMProvider,
    context: PromptContext,
    *,
    limit: int = MAX_SUGGESTED_TESTS,
    max_tokens: int | None = None,
) -> list[str]:
    """Ask the model which tests would catch a regression in this change.

    Unlike :func:`generate_findings` this never raises: a missing test suggestion is a
    missing nicety, and an analysis that fails because the model would not produce JSON
    for an optional field is a worse outcome than an analysis with no suggestions.

    Args:
        provider: The LLM provider to call.
        context: The pull-request context.
        limit: Maximum suggestions returned.
        max_tokens: Output cap; ``None`` uses ``settings.llm_max_tokens``.

    Returns:
        De-duplicated, redacted, non-empty suggestions — ``[]`` on any failure.
    """
    try:
        payload, response = complete_json(
            provider,
            build_test_suggestion_prompt(context),
            SUGGESTED_TESTS_SCHEMA,
            max_tokens=max_tokens,
        )
    except Exception as exc:  # noqa: BLE001 - suggestions are optional by design
        logger.warning(
            "findings.test_suggestions_failed",
            provider=getattr(provider, "name", "llm"),
            error=redact_secrets(str(exc))[:200],
        )
        return []

    suggestions: list[str] = []
    for raw in payload.get("tests") or ():
        text = redact_secrets(str(raw)).strip()
        if text and text not in suggestions:
            suggestions.append(text)
        if len(suggestions) >= max(1, limit):
            break
    logger.debug(
        "findings.test_suggestions",
        provider=response.provider,
        suggestions=len(suggestions),
    )
    return suggestions


# ======================================================================== conversion ===


def llm_findings_to_create(
    findings: Sequence[LLMFinding],
    scope: FindingScope,
    *,
    symbol_ids: Mapping[str, UUID] | None = None,
) -> list[FindingCreate]:
    """Project validated :class:`LLMFinding` objects onto persistable rows.

    The ``dedupe_key`` is computed with the same recipe the deterministic rules use
    (:func:`app.services.risk.rules.dedupe_key`), which is what lets a rule finding and an
    LLM finding about the same problem collapse into one comment rather than two.

    Args:
        findings: Findings that already passed :func:`generate_findings`.
        scope: The analysis, pull-request and repository ids to stamp on each row.
        symbol_ids: Optional ``"path:line" -> symbol id`` map, so a finding can be linked
            to the symbol it is about.

    Returns:
        One :class:`~app.schemas.finding.FindingCreate` per finding, in input order.
    """
    lookup = symbol_ids or {}
    rows: list[FindingCreate] = []
    for finding in findings:
        message = finding.explanation.strip() or finding.title
        rows.append(
            FindingCreate(
                pr_analysis_id=scope.pr_analysis_id,
                pull_request_id=scope.pull_request_id,
                repository_id=scope.repository_id,
                symbol_id=lookup.get(f"{finding.file}:{finding.line}"),
                file_path=finding.file,
                line=finding.line,
                end_line=None,
                severity=finding.severity,
                confidence=finding.confidence,
                category=finding.category,
                source=FindingSource.LLM,
                status=FindingStatus.PENDING,
                title=redact_secrets(finding.title)[:300],
                message=redact_secrets(message),
                explanation=redact_secrets(finding.explanation),
                evidence=[redact_secrets(item) for item in finding.evidence],
                suggested_action=(
                    redact_secrets(finding.suggested_action) if finding.suggested_action else None
                ),
                suggested_tests=[redact_secrets(item) for item in finding.suggested_tests],
                rule_id=None,
                dedupe_key=dedupe_key(finding.category, finding.file, finding.line, finding.title),
            )
        )
    return rows


# ======================================================================== validation ===


@dataclass(frozen=True, slots=True)
class _Scope:
    """The diff footprint a finding must land inside.

    Attributes:
        files: Repository-relative paths the pull request touched.
        lines: ``path -> added line numbers`` for those files.
    """

    files: frozenset[str]
    lines: Mapping[str, frozenset[int]]


def _scope_of(
    context: PromptContext,
    changed_files: Iterable[str] | None,
    changed_lines: Mapping[str, Iterable[int]] | None,
) -> _Scope:
    """Resolve the validation scope from explicit arguments, else from the context."""
    stored = context.scope
    raw_files = changed_files if changed_files is not None else stored.get("changed_files") or ()
    raw_lines = changed_lines if changed_lines is not None else stored.get("changed_lines") or {}

    files = frozenset(_normalise_path(path) for path in raw_files if str(path).strip())
    lines = {
        _normalise_path(path): frozenset(int(line) for line in values)
        for path, values in (raw_lines or {}).items()
        if str(path).strip()
    }
    # A path with recorded lines is a changed path, even if the caller forgot to list it.
    return _Scope(files=files | frozenset(lines), lines=lines)


def _validate(
    finding: LLMFinding,
    *,
    files: frozenset[str],
    lines: Mapping[str, frozenset[int]],
    line_context: int,
    evidence_index: frozenset[str],
    require_all_evidence: bool,
) -> tuple[str | None, LLMFinding]:
    """Check one finding against the evidence.

    Returns:
        ``(reason, finding)`` — ``reason`` is ``None`` when the finding survives, and the
        returned finding may have had its line removed (demoted to file level).
    """
    path = _normalise_path(finding.file)
    if not path:
        return "no_file", finding
    # An empty file set means the caller could not tell us what changed. Scope checks are
    # then skipped rather than silently rejecting everything.
    if files and path not in files:
        return "file_not_in_diff", finding

    supported = _evidence_supported(finding.evidence, evidence_index)
    if not finding.evidence:
        return "no_evidence", finding
    if evidence_index:
        if require_all_evidence and supported < len(finding.evidence):
            return "unsupported_evidence", finding
        if not require_all_evidence and supported == 0:
            return "unsupported_evidence", finding

    adjusted = finding
    if finding.line is not None:
        touched = lines.get(path)
        if touched and not _near_changed_line(finding.line, touched, line_context):
            adjusted = finding.model_copy(update={"line": None})
    if adjusted.file != path:
        adjusted = adjusted.model_copy(update={"file": path})
    return None, adjusted


def _near_changed_line(line: int, touched: frozenset[int], context: int) -> bool:
    """Whether ``line`` sits within ``context`` lines of something the diff added."""
    slack = max(0, context)
    return any(abs(line - changed) <= slack for changed in touched)


def _evidence_index(context: PromptContext) -> frozenset[str]:
    """Build the set of normalised evidence lines the prompt actually contained.

    Derived by re-rendering the block rather than by reading ``context.evidence``
    directly, so the index is exactly what the model saw — including the elision that
    :func:`~app.services.ai.prompts.render_evidence_block` applies past its record cap.
    A finding citing a record that was elided out of the prompt is a finding citing
    something the model could not have read.
    """
    block = render_evidence_block(context)
    index: set[str] = set()
    for raw in block.splitlines():
        line = raw.strip()
        if not line or line.startswith("###"):
            continue
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        normalised = _normalise_claim(line)
        if normalised:
            index.add(normalised)
    for _title, body in context.sections:
        for raw in str(body).splitlines():
            normalised = _normalise_claim(raw)
            if normalised:
                index.add(normalised)
    return frozenset(index)


def _evidence_supported(claims: Sequence[str], index: frozenset[str]) -> int:
    """Count how many of ``claims`` correspond to a real line of the evidence block."""
    if not index:
        return len(claims)
    return sum(1 for claim in claims if _is_supported(_normalise_claim(claim), index))


def _is_supported(claim: str, index: frozenset[str]) -> bool:
    """Whether one normalised claim quotes, or is quoted by, a real evidence line."""
    if not claim:
        return False
    if claim in index:
        return True
    long_enough = len(claim) >= MIN_EVIDENCE_MATCH_CHARS
    for line in index:
        if long_enough and claim in line:
            return True
        if len(line) >= MIN_EVIDENCE_MATCH_CHARS and line in claim:
            return True
    return False


def _normalise_claim(text: str) -> str:
    """Collapse whitespace and case so quoting differences do not lose a finding."""
    return " ".join(str(text or "").split()).casefold()


def _normalise_path(path: Any) -> str:
    """Normalise a path to the repository-relative POSIX form the analyzer emits."""
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")
