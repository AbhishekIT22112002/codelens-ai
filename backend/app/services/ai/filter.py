"""The gate every finding passes before it can reach a pull request (ADR-0009).

Signal beats noise, and the arithmetic is unforgiving: a bot that posts fifteen style
nits alongside one real breaking change has *hidden* the breaking change. Reviewers do
not grade comments individually; they form one judgement about whether the bot is worth
reading, and they form it early. So nothing is published on trust. Six stages run in a
fixed order, and each one has to be passed:

1. **Confidence** — below ``settings.finding_confidence_threshold`` (0.70), out.
2. **Evidence** — a finding with no evidence, or whose evidence points at a file the
   analysis never saw, is unsupported. Unsupported findings are dropped, not softened.
3. **Line scope** — the finding must land within :data:`LINE_CONTEXT` lines of something
   the diff added. A mature repository has thousands of pre-existing issues; commenting
   on one is how a review tool gets muted.
4. **Deduplication** — by :meth:`app.models.finding.Finding.compute_dedupe_key`, keeping
   the most severe and then most confident of the collisions.
5. **Severity** — below ``settings.min_severity_to_publish``, dashboard only.
6. **Cap** — at most ``settings.max_inline_comments``, most severe first.

Nothing is thrown away
----------------------
Every rejected finding comes back in :attr:`FilterResult.suppress` with a reason and
``status=SUPPRESSED``, ready to be persisted. That is not bookkeeping: it is the only way
precision can be *measured* rather than guessed. Tuning a threshold against "it feels
noisier lately" is how these systems rot; tuning it against a table of what was
suppressed and what turned out to matter is engineering.

The one canonical dedupe key
----------------------------
Rule findings arrive with a key computed by :func:`app.services.risk.rules.dedupe_key`,
whose line bucketing differs from the model's. This module **recomputes** every key with
:meth:`Finding.compute_dedupe_key` before deduplicating, so a rule finding and an LLM
finding about the same problem land on the same key and collapse into one comment. The
model's static method is the single source of truth for that identity, as the
``findings.dedupe_key`` column requires — it participates in
``UniqueConstraint(pr_analysis_id, dedupe_key)``, and two producers disagreeing about it
would mean two rows and two comments for one problem.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from app.core.config import settings
from app.core.logging import get_logger
from app.models.enums import SEVERITY_ORDER, FindingSource, FindingStatus, Severity
from app.models.finding import Finding
from app.schemas.finding import FindingCreate, coerce_severity
from app.services.risk.rules import LINE_CONTEXT

__all__ = [
    "DROP_REASONS",
    "FilterResult",
    "FindingFilter",
    "canonical_dedupe_key",
    "filter_to_changed_lines",
    "merge_rule_and_llm_findings",
]

logger = get_logger(__name__)

#: Every reason a finding can be suppressed, with the sentence shown on the dashboard.
#: The set is closed on purpose: an unexplained suppression is indistinguishable from a
#: bug, and these strings are what a precision review is conducted against.
DROP_REASONS: Final[Mapping[str, str]] = {
    "confidence_below_threshold": "Confidence below the publishing threshold.",
    "no_evidence": "The finding cited no evidence.",
    "unsupported_evidence": "The cited evidence does not match anything the analysis saw.",
    "file_not_in_diff": "The file is not part of this pull request.",
    "outside_changed_lines": "The line was not changed by this pull request.",
    "duplicate": "A more severe finding already reports this problem.",
    "already_reported": "Already reported on this pull request.",
    "below_min_severity": "Below the minimum severity published as an inline comment.",
    "over_comment_cap": "Beyond the per-pull-request comment cap.",
}

#: Matches a ``path/to/file.ext[:line]`` reference inside an evidence string.
_PATH_REFERENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w./-])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,10})(?::\d+)?"
)


# ============================================================================ result ===


@dataclass(slots=True)
class FilterResult:
    """The outcome of one filtering pass.

    Attributes:
        publish: Findings cleared for GitHub, most severe first. ``status`` is left at
            :attr:`FindingStatus.PENDING`; the publisher marks them published.
        suppress: Everything else, stamped ``status=SUPPRESSED`` and ready to persist.
        reasons: ``dedupe_key -> reason code`` for every suppressed finding. Codes are
            keys of :data:`DROP_REASONS`. Duplicates share a key by construction, so the
            map holds one reason per distinct problem, not per suppressed row.
        stats: Counters per stage, for the dashboard and for tuning the thresholds.
    """

    publish: list[FindingCreate] = field(default_factory=list)
    suppress: list[FindingCreate] = field(default_factory=list)
    reasons: dict[str, str] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """Findings that entered the filter."""
        return len(self.publish) + len(self.suppress)

    def reason_text(self, finding: FindingCreate) -> str:
        """Human-readable explanation of why ``finding`` was suppressed."""
        code = self.reasons.get(finding.dedupe_key, "")
        return DROP_REASONS.get(code, code)


# =========================================================================== helpers ===


def canonical_dedupe_key(finding: FindingCreate) -> str:
    """Compute the one dedupe key CodeLens recognises.

    Args:
        finding: The candidate finding.

    Returns:
        The 64-character digest from :meth:`Finding.compute_dedupe_key`, computed from the
        finding's *current* category, path, line and title — not from whatever key the
        producer stamped on it.
    """
    return Finding.compute_dedupe_key(
        finding.category,
        finding.file_path,
        finding.line,
        finding.title,
    )


def filter_to_changed_lines(
    findings: Sequence[FindingCreate],
    changed_lines: Mapping[str, Iterable[int]],
    *,
    context: int = LINE_CONTEXT,
) -> tuple[list[FindingCreate], list[tuple[FindingCreate, str]]]:
    """Split findings into those the pull request may be commented on, and the rest.

    The same predicate as
    :func:`codelens_analyzer.static_analysis.normalizer.filter_to_changed_lines`, applied
    to :class:`~app.schemas.finding.FindingCreate` and returning the rejects with a
    reason rather than discarding them — ADR-0009 requires every drop to be accounted
    for.

    A file-level finding (``line is None``) survives as long as its file is in the diff:
    a lockfile advisory or a module-level type error has no line to land on.

    Args:
        findings: The candidates.
        changed_lines: ``path -> added line numbers`` for this pull request. An empty
            mapping disables the check rather than rejecting everything, because "we
            could not compute the diff" must not read as "nothing changed".
        context: Lines of slack around a changed line. Three catches the common case
            where an edit on line 40 breaks the signature on line 38.

    Returns:
        ``(kept, dropped)`` where each dropped entry carries its reason code.
    """
    if not changed_lines:
        return list(findings), []

    normalised = {
        _normalise_path(path): {int(line) for line in lines}
        for path, lines in changed_lines.items()
        if str(path).strip()
    }
    slack = max(0, context)
    kept: list[FindingCreate] = []
    dropped: list[tuple[FindingCreate, str]] = []
    for finding in findings:
        path = _normalise_path(finding.file_path)
        touched = normalised.get(path)
        if touched is None:
            dropped.append((finding, "file_not_in_diff"))
            continue
        if finding.line is None:
            kept.append(finding)
            continue
        start = max(1, finding.line - slack)
        end = max(finding.end_line or finding.line, finding.line) + slack
        if any(start <= line <= end for line in touched):
            kept.append(finding)
        else:
            dropped.append((finding, "outside_changed_lines"))
    return kept, dropped


def merge_rule_and_llm_findings(
    rule_findings: Sequence[FindingCreate],
    llm_findings: Sequence[FindingCreate],
) -> list[FindingCreate]:
    """Combine deterministic and model findings, letting the deterministic ones win.

    When both producers describe the same problem, the rule finding is kept: it was
    derived from a parse, a resolved graph edge and a diff, so its severity, confidence
    and location are reproducible, while the model's are a judgement. What the model
    *does* contribute is prose — the explanation of why the fact matters — so its
    explanation is appended to the rule finding's, and its suggested action and tests fill
    any gap the rule left.

    Two findings count as the same problem when their canonical dedupe keys match, or
    when they share a category, a file and a line bucket — which is how "Signature change
    to X may break 3 callers" collapses onto "Potential breaking change in X".

    Args:
        rule_findings: Deterministic findings from :mod:`app.services.risk.rules`.
        llm_findings: Validated model findings, already projected onto
            :class:`FindingCreate` by
            :func:`app.services.ai.findings.llm_findings_to_create`.

    Returns:
        The rule findings (some with merged explanations) followed by the model findings
        that described something the rules did not.
    """
    merged: list[FindingCreate] = []
    by_key: dict[str, int] = {}
    by_place: dict[tuple[str, str, int | str], int] = {}

    for finding in rule_findings:
        stamped = _with_key(finding)
        position = len(merged)
        merged.append(stamped)
        by_key.setdefault(stamped.dedupe_key, position)
        by_place.setdefault(_place(stamped), position)

    adopted = 0
    for finding in llm_findings:
        stamped = _with_key(finding)
        existing = by_key.get(stamped.dedupe_key)
        if existing is None:
            existing = by_place.get(_place(stamped))
        if existing is None:
            merged.append(stamped)
            by_key.setdefault(stamped.dedupe_key, len(merged) - 1)
            by_place.setdefault(_place(stamped), len(merged) - 1)
            continue
        merged[existing] = _absorb(merged[existing], stamped)
        adopted += 1

    logger.info(
        "filter.merged",
        rule_findings=len(rule_findings),
        llm_findings=len(llm_findings),
        merged_into_rules=adopted,
        total=len(merged),
    )
    return merged


def _absorb(rule_finding: FindingCreate, llm_finding: FindingCreate) -> FindingCreate:
    """Fold an LLM finding's prose into the rule finding that outranks it."""
    updates: dict[str, object] = {}

    explanation = (rule_finding.explanation or "").strip()
    addition = (llm_finding.explanation or "").strip()
    if addition and addition not in explanation:
        updates["explanation"] = f"{explanation}\n\n{addition}".strip()

    if not rule_finding.suggested_action and llm_finding.suggested_action:
        updates["suggested_action"] = llm_finding.suggested_action

    if llm_finding.suggested_tests:
        tests = list(rule_finding.suggested_tests)
        for test in llm_finding.suggested_tests:
            if test not in tests:
                tests.append(test)
        updates["suggested_tests"] = tests

    if llm_finding.evidence:
        evidence = list(rule_finding.evidence)
        for item in llm_finding.evidence:
            if item not in evidence:
                evidence.append(item)
        updates["evidence"] = evidence

    return rule_finding.model_copy(update=updates) if updates else rule_finding


# ============================================================================ filter ===


class FindingFilter:
    """ADR-0009's publishing gate, in its normative order.

    Attributes:
        confidence_threshold: Minimum confidence to survive stage 1.
        min_severity: Minimum severity published inline (stage 5).
        max_inline_comments: Comment cap (stage 6).
        line_context: Slack around a changed line (stage 3).
    """

    def __init__(
        self,
        *,
        confidence_threshold: float | None = None,
        min_severity: Severity | str | None = None,
        max_inline_comments: int | None = None,
        line_context: int = LINE_CONTEXT,
    ) -> None:
        """Configure the gate, defaulting every threshold to settings.

        Args:
            confidence_threshold: ``None`` uses ``settings.finding_confidence_threshold``.
            min_severity: ``None`` uses ``settings.min_severity_to_publish``.
            max_inline_comments: ``None`` uses ``settings.max_inline_comments``.
            line_context: Lines of slack around a changed line.
        """
        threshold = (
            confidence_threshold
            if confidence_threshold is not None
            else settings.finding_confidence_threshold
        )
        self.confidence_threshold = min(max(float(threshold), 0.0), 1.0)
        self.min_severity = coerce_severity(
            min_severity if min_severity is not None else settings.min_severity_to_publish
        )
        self.max_inline_comments = max(
            0,
            int(
                max_inline_comments
                if max_inline_comments is not None
                else settings.max_inline_comments
            ),
        )
        self.line_context = max(0, int(line_context))

    def apply(
        self,
        candidates: Sequence[FindingCreate],
        *,
        changed_lines: Mapping[str, Iterable[int]],
        existing_keys: Iterable[str] = (),
        known_paths: Iterable[str] | None = None,
    ) -> FilterResult:
        """Run the six stages and return what may be published, plus every rejection.

        Args:
            candidates: Merged rule and model findings.
            changed_lines: ``path -> added line numbers`` for this pull request.
            existing_keys: Dedupe keys already reported on this pull request — normally
                :meth:`app.repositories.finding.FindingRepo.existing_dedupe_keys`. A
                candidate matching one of these is suppressed as ``already_reported``
                rather than posted twice on a re-run.
            known_paths: Every path the analysis actually saw — normally the indexed
                version's whole file list, **not** just the changed files: a breaking-change
                finding's best evidence is a caller in a file the diff did *not* touch.
                ``None`` disables the path check entirely rather than defaulting to the
                changed set, because defaulting there would suppress exactly the findings
                this product exists to produce.

        Returns:
            A :class:`FilterResult`. ``publish`` is ordered most severe and most confident
            first, which is also the order the comment cap applied.
        """
        stamped = [_with_key(finding) for finding in candidates]
        stats = {"candidates": len(stamped)}
        result = FilterResult(stats=stats)

        surviving = self._stage_confidence(stamped, result, stats)
        paths = _path_set(known_paths)
        surviving = self._stage_evidence(surviving, result, stats, paths)
        surviving = self._stage_line_scope(surviving, result, stats, changed_lines)
        surviving = self._stage_dedupe(surviving, result, stats, frozenset(existing_keys))
        surviving = self._stage_severity(surviving, result, stats)
        self._stage_cap(surviving, result, stats)

        stats["published"] = len(result.publish)
        stats["suppressed"] = len(result.suppress)
        logger.info("filter.applied", **stats, thresholds=self._thresholds())
        return result

    # ---------------------------------------------------------------------- stages ---

    def _stage_confidence(
        self,
        findings: Sequence[FindingCreate],
        result: FilterResult,
        stats: dict[str, int],
    ) -> list[FindingCreate]:
        """Stage 1: drop anything the producer was not confident about."""
        kept: list[FindingCreate] = []
        for finding in findings:
            if finding.confidence < self.confidence_threshold:
                _reject(result, finding, "confidence_below_threshold")
            else:
                kept.append(finding)
        stats["dropped_confidence"] = len(findings) - len(kept)
        return kept

    def _stage_evidence(
        self,
        findings: Sequence[FindingCreate],
        result: FilterResult,
        stats: dict[str, int],
        known_paths: frozenset[str],
    ) -> list[FindingCreate]:
        """Stage 2: every claim must point at something the analysis actually saw.

        The check is deliberately narrow, because the deep verbatim comparison against
        the prompt already happened in :func:`app.services.ai.findings.generate_findings`,
        where the evidence bundle was in scope. What is left to catch here — and what
        catches rule findings too — is a claim naming a *file* this analysis never saw,
        which is the shape a hallucinated call site takes. When the caller supplies no
        path set the stage still enforces that a finding cites *something*.
        """
        kept: list[FindingCreate] = []
        for finding in findings:
            claims = [item for item in finding.evidence if str(item).strip()]
            if not claims:
                _reject(result, finding, "no_evidence")
                continue
            if known_paths and not _paths_are_known(claims, known_paths, finding.file_path):
                _reject(result, finding, "unsupported_evidence")
                continue
            kept.append(finding)
        stats["dropped_evidence"] = len(findings) - len(kept)
        return kept

    def _stage_line_scope(
        self,
        findings: Sequence[FindingCreate],
        result: FilterResult,
        stats: dict[str, int],
        changed_lines: Mapping[str, Iterable[int]],
    ) -> list[FindingCreate]:
        """Stage 3: the finding must land on a line this pull request touched."""
        kept, dropped = filter_to_changed_lines(
            findings,
            changed_lines,
            context=self.line_context,
        )
        for finding, reason in dropped:
            _reject(result, finding, reason)
        stats["dropped_line_scope"] = len(dropped)
        return kept

    def _stage_dedupe(
        self,
        findings: Sequence[FindingCreate],
        result: FilterResult,
        stats: dict[str, int],
        existing_keys: frozenset[str],
    ) -> list[FindingCreate]:
        """Stage 4: one comment per problem, keeping the most severe report of it."""
        winners: dict[str, FindingCreate] = {}
        losers: list[tuple[FindingCreate, str]] = []
        for finding in findings:
            key = finding.dedupe_key
            if key in existing_keys:
                losers.append((finding, "already_reported"))
                continue
            incumbent = winners.get(key)
            if incumbent is None:
                winners[key] = finding
                continue
            if _rank(finding) > _rank(incumbent):
                winners[key] = finding
                losers.append((incumbent, "duplicate"))
            else:
                losers.append((finding, "duplicate"))

        for finding, reason in losers:
            _reject(result, finding, reason)
        stats["dropped_duplicate"] = len(losers)
        return list(winners.values())

    def _stage_severity(
        self,
        findings: Sequence[FindingCreate],
        result: FilterResult,
        stats: dict[str, int],
    ) -> list[FindingCreate]:
        """Stage 5: below the publish floor goes to the dashboard, not the pull request."""
        floor = SEVERITY_ORDER[self.min_severity]
        kept: list[FindingCreate] = []
        for finding in findings:
            if SEVERITY_ORDER.get(finding.severity, 0) < floor:
                _reject(result, finding, "below_min_severity")
            else:
                kept.append(finding)
        stats["dropped_severity"] = len(findings) - len(kept)
        return kept

    def _stage_cap(
        self,
        findings: Sequence[FindingCreate],
        result: FilterResult,
        stats: dict[str, int],
    ) -> None:
        """Stage 6: bound the comment volume, most severe and most confident first."""
        ranked = sorted(findings, key=_rank, reverse=True)
        result.publish = [
            finding.model_copy(update={"status": FindingStatus.PENDING})
            for finding in ranked[: self.max_inline_comments]
        ]
        for finding in ranked[self.max_inline_comments :]:
            _reject(result, finding, "over_comment_cap")
        stats["dropped_cap"] = max(0, len(ranked) - self.max_inline_comments)

    # ---------------------------------------------------------------------- config ---

    def _thresholds(self) -> dict[str, object]:
        """The configuration this pass ran with, for the log line."""
        return {
            "confidence": self.confidence_threshold,
            "min_severity": self.min_severity.value,
            "max_inline_comments": self.max_inline_comments,
            "line_context": self.line_context,
        }


# ========================================================================== internals ===


def _reject(result: FilterResult, finding: FindingCreate, reason: str) -> None:
    """Record one suppression, stamping the row so it persists as SUPPRESSED."""
    result.suppress.append(finding.model_copy(update={"status": FindingStatus.SUPPRESSED}))
    result.reasons[finding.dedupe_key] = reason
    logger.debug(
        "filter.suppressed",
        reason=reason,
        severity=finding.severity.value,
        confidence=finding.confidence,
        source=_source_value(finding),
        file=finding.file_path,
        line=finding.line,
    )


def _with_key(finding: FindingCreate) -> FindingCreate:
    """Return ``finding`` carrying the canonical dedupe key."""
    key = canonical_dedupe_key(finding)
    return finding if finding.dedupe_key == key else finding.model_copy(update={"dedupe_key": key})


def _rank(finding: FindingCreate) -> tuple[int, float]:
    """Sort key placing the most severe, then most confident, finding first."""
    return SEVERITY_ORDER.get(finding.severity, 0), float(finding.confidence or 0.0)


def _place(finding: FindingCreate) -> tuple[str, str, int | str]:
    """Category, file and line bucket — the identity a rewritten title does not change."""
    bucket: int | str = "-" if finding.line is None else finding.line // 10
    return finding.category.value, _normalise_path(finding.file_path), bucket


def _path_set(known_paths: Iterable[str] | None) -> frozenset[str]:
    """Resolve the set of paths evidence is allowed to reference.

    An empty result means "do not check", which is what ``known_paths=None`` asks for.
    Falling back to the changed files would be actively wrong: a resolved caller in an
    untouched file is the strongest evidence CodeLens produces.
    """
    if known_paths is None:
        return frozenset()
    return frozenset(_normalise_path(path) for path in known_paths if str(path).strip())


def _paths_are_known(
    claims: Sequence[str],
    known_paths: frozenset[str],
    own_path: str,
) -> bool:
    """Whether every file path an evidence string names is one the analysis saw.

    Evidence that names no path at all passes: plenty of legitimate evidence is a metric
    or a signature, not a location. What cannot pass is a path the analysis never
    produced, because that is a citation of a file the model imagined.
    """
    allowed = known_paths | {_normalise_path(own_path)}
    for claim in claims:
        for match in _PATH_REFERENCE_RE.finditer(str(claim)):
            if _normalise_path(match.group(1)) not in allowed:
                return False
    return True


def _source_value(finding: FindingCreate) -> str:
    """The finding's source as a string, for logging."""
    source = finding.source
    return source.value if isinstance(source, FindingSource) else str(source)


def _normalise_path(path: object) -> str:
    """Normalise a path to the repository-relative POSIX form the analyzer emits."""
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")
