"""The "CodeLens AI" check run — the status CodeLens reports on a commit.

A check run is the compact, machine-readable half of CodeLens' output: a conclusion, a
one-line title, a short summary, and file annotations that GitHub renders inline in the
Files-changed tab. The conversational half is :mod:`app.services.github.review`.

Lifecycle::

    publisher = CheckRunPublisher(client, repository)
    check_run_id = publisher.start(pull_request, head_sha)  # status=in_progress
    ...  # run the analysis
    publisher.complete(check_run_id, pr_analysis, findings)  # conclusion + annotations

    # or, if the analysis blew up:
    publisher.fail(check_run_id, str(exc))

**Conclusion policy** (:data:`CONCLUSION_POLICY`), deliberately narrow because a required
check that concludes ``failure`` blocks a merge:

===================================  ==========  ==============================
Highest severity published            Conclusion  Effect on a required check
===================================  ==========  ==============================
``critical``                          failure     blocks the merge
``high``                              neutral     visible, does not block
``medium`` / ``low`` / ``info``       success     green
nothing                               success     green
analysis error (:meth:`fail`)         neutral     never blocks on our own bug
===================================  ==========  ==============================

Only ``critical`` blocks. CodeLens advises; a tool that blocks merges on its own
false positives loses the argument once and then gets uninstalled (ADR-0009).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from app.core.config import settings
from app.core.logging import get_logger
from app.models.enums import SEVERITY_ORDER, Severity
from app.services.github.client import redact_secrets
from app.services.github.markdown import (
    cap_body,
    dashboard_pr_url,
    render_check_summary,
    sanitize,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.models.finding import Finding
    from app.models.pr_analysis import PRAnalysis
    from app.models.pull_request import PullRequest
    from app.models.repository import Repository
    from app.services.github.client import GitHubClient

__all__ = [
    "CHECK_RUN_NAME",
    "CONCLUSION_POLICY",
    "MAX_ANNOTATIONS",
    "CheckRunPublisher",
]

logger = get_logger(__name__)

#: The check run's name, as it appears in the Checks tab. Stable: GitHub keys a required
#: status check on this string, so renaming it would silently un-require the check.
CHECK_RUN_NAME: Final[str] = "CodeLens AI"

#: GitHub accepts at most 50 annotations per check-run request. The rest of the findings
#: are in the summary and in the review, so a second request would add noise, not signal.
MAX_ANNOTATIONS: Final[int] = 50

#: Highest published severity -> check-run conclusion. See the module docstring.
CONCLUSION_POLICY: Final[dict[Severity, str]] = {
    Severity.CRITICAL: "failure",
    Severity.HIGH: "neutral",
    Severity.MEDIUM: "success",
    Severity.LOW: "success",
    Severity.INFO: "success",
}

#: Conclusion used when CodeLens itself failed. Never ``failure``: our outage must not
#: block somebody else's merge.
ERROR_CONCLUSION: Final[str] = "neutral"

#: Severity -> GitHub annotation level (GitHub only has three).
ANNOTATION_LEVELS: Final[dict[Severity, str]] = {
    Severity.CRITICAL: "failure",
    Severity.HIGH: "failure",
    Severity.MEDIUM: "warning",
    Severity.LOW: "notice",
    Severity.INFO: "notice",
}

#: GitHub's caps on the annotation fields (title 255, message and raw_details 64 KB). The
#: message is held far below its ceiling on purpose: an annotation is a margin note.
ANNOTATION_TITLE_LIMIT: Final[int] = 200
ANNOTATION_MESSAGE_LIMIT: Final[int] = 1500
ANNOTATION_DETAILS_LIMIT: Final[int] = 3000

#: GitHub's cap on ``output.title``.
CHECK_TITLE_LIMIT: Final[int] = 255

#: GitHub's hard cap on ``annotations[].title``, enforced by :func:`_clamp` *after*
#: sanitising rather than by the ``limit`` handed to
#: :func:`~app.services.github.markdown.sanitize`. ``sanitize`` caps its *input*, then
#: defuses ``@mention`` autolinking by inserting an empty HTML comment at each mention
#: site — so a finding title packed with mentions comes back several times longer than the
#: limit that was asked for. A title over 255 characters makes GitHub reject the whole
#: check-run request with a 422, which would leave the run stuck in ``in_progress``, and
#: finding titles come from an analysed repository and from an LLM.
ANNOTATION_TITLE_HARD_LIMIT: Final[int] = 255


class CheckRunPublisher:
    """Creates and completes the CodeLens check run for one pull request.

    Args:
        client: A :class:`~app.services.github.client.GitHubClient` authenticated for the
            installation that covers ``repository``.
        repository: The repository being analysed. Supplies the owner/name pair and the
            dashboard link; nothing here writes to the database.

    """

    def __init__(self, client: GitHubClient, repository: Repository) -> None:
        self._client = client
        self._repository = repository
        self._owner = repository.owner
        self._name = repository.name

    # ------------------------------------------------------------------ start --

    def start(self, pull_request: PullRequest, head_sha: str) -> int:
        """Create the check run in the ``in_progress`` state.

        Called before the analysis begins, so the pull request shows that CodeLens picked
        the commit up rather than staying silent for a minute.

        Args:
            pull_request: The pull request being analysed.
            head_sha: The commit the check reports on. Passed explicitly rather than read
                off ``pull_request`` because a synchronize event may already have advanced
                the row, and the check must name the commit actually analysed.

        Returns:
            GitHub's numeric check-run id, to be stored in ``pr_analyses.check_run_id``
            and passed back to :meth:`complete` or :meth:`fail`.

        Raises:
            ExternalServiceError: When GitHub refuses to create the check run — most often
                because the App was never granted ``checks: write``. Publishing is not
                load-bearing for the analysis itself, so the orchestrator should treat
                this as non-fatal and carry on.

        """
        payload = self._client.create_check_run(
            self._owner,
            self._name,
            check_name=CHECK_RUN_NAME,
            head_sha=head_sha,
            status="in_progress",
            started_at=datetime.now(tz=UTC),
            details_url=self._details_url(pull_request),
            external_id=str(pull_request.id),
            output={
                "title": "Analysing",
                "summary": (
                    "CodeLens is indexing the changed symbols and tracing their "
                    "dependents. This usually takes under a minute."
                ),
            },
        )
        check_run_id = int(payload.get("id") or 0)
        logger.info(
            "check_run_started",
            repository=self._repository.full_name,
            number=pull_request.number,
            head_sha=head_sha,
            check_run_id=check_run_id,
        )
        return check_run_id

    # --------------------------------------------------------------- complete --

    def complete(
        self,
        check_run_id: int,
        pr_analysis: PRAnalysis,
        findings: Sequence[Finding],
    ) -> None:
        """Finish the check run with a conclusion, a summary and annotations.

        Args:
            check_run_id: The id returned by :meth:`start`.
            pr_analysis: The completed analysis; supplies the risk score and the counters
                rendered into the summary.
            findings: The findings that reached GitHub. The conclusion is derived from
                their highest severity — see :data:`CONCLUSION_POLICY`.

        Raises:
            ExternalServiceError: When GitHub refuses the update. Non-fatal for the
                analysis; the result is already persisted.

        """
        conclusion = self.conclusion_for(findings)
        annotations = self.annotations_for(findings)
        output: dict[str, Any] = {
            "title": self.title_for(pr_analysis),
            "summary": render_check_summary(
                pr_analysis,
                findings,
                repository=self._repository,
                dashboard_url=self._details_url_for_analysis(pr_analysis),
            ),
        }
        if annotations:
            output["annotations"] = annotations

        self._client.update_check_run(
            self._owner,
            self._name,
            check_run_id,
            status="completed",
            conclusion=conclusion,
            completed_at=datetime.now(tz=UTC),
            output=output,
            details_url=self._details_url_for_analysis(pr_analysis),
        )
        logger.info(
            "check_run_completed",
            repository=self._repository.full_name,
            check_run_id=int(check_run_id),
            conclusion=conclusion,
            findings=len(findings),
            annotations=len(annotations),
            risk_score=pr_analysis.risk_score,
        )

    def fail(self, check_run_id: int, message: str) -> None:
        """Finish the check run after the analysis failed.

        Concludes ``neutral``, never ``failure``: a CodeLens bug, a clone timeout or a
        rate-limited API must never be the reason somebody cannot merge.

        Args:
            check_run_id: The id returned by :meth:`start`.
            message: What went wrong. Scrubbed with
                :func:`~codelens_analyzer.security.redaction.redact_secrets` before it is
                shown, because an error can easily quote a tokenised clone URL.

        Raises:
            ExternalServiceError: When GitHub refuses the update.

        """
        detail = sanitize(redact_secrets(str(message or "")), limit=ANNOTATION_MESSAGE_LIMIT)
        summary = cap_body(
            "CodeLens could not finish analysing this commit, so no risk score was "
            "produced. The pull request is unaffected — nothing was blocked.\n\n"
            f"```\n{detail or 'No further detail was recorded.'}\n```\n\n"
            "The job is retried automatically; a repeat failure is visible in the "
            "CodeLens dashboard with its full stage timeline."
        )
        self._client.update_check_run(
            self._owner,
            self._name,
            check_run_id,
            status="completed",
            conclusion=ERROR_CONCLUSION,
            completed_at=datetime.now(tz=UTC),
            output={"title": "Analysis failed", "summary": summary},
        )
        logger.warning(
            "check_run_failed",
            repository=self._repository.full_name,
            check_run_id=int(check_run_id),
            conclusion=ERROR_CONCLUSION,
        )

    # ------------------------------------------------------------------ policy --

    def conclusion_for(self, findings: Sequence[Finding]) -> str:
        """Return the check-run conclusion for a set of findings.

        Args:
            findings: The findings that reached GitHub.

        Returns:
            ``"failure"`` when anything is ``critical``, ``"neutral"`` when the worst is
            ``high``, otherwise ``"success"`` — see :data:`CONCLUSION_POLICY`.

        """
        if not findings:
            return "success"
        worst = max(
            (_severity(finding) for finding in findings),
            key=lambda severity: SEVERITY_ORDER[severity],
        )
        return CONCLUSION_POLICY[worst]

    def title_for(self, pr_analysis: PRAnalysis) -> str:
        """Return the check-run title, e.g. ``"Risk: HIGH (76/100)"``.

        Args:
            pr_analysis: The completed analysis.

        Returns:
            A title within GitHub's 255-character limit.

        """
        level = getattr(pr_analysis.risk_level, "value", pr_analysis.risk_level)
        score = pr_analysis.risk_score
        if level and score is not None:
            title = f"Risk: {str(level).upper()} ({int(round(score))}/100)"
        elif level:
            title = f"Risk: {str(level).upper()}"
        elif score is not None:
            title = f"Risk score: {int(round(score))}/100"
        else:
            title = "Analysis complete"
        return _clamp(
            sanitize(title, limit=CHECK_TITLE_LIMIT, allow_newlines=False),
            CHECK_TITLE_LIMIT,
        )

    def annotations_for(self, findings: Sequence[Finding]) -> list[dict[str, Any]]:
        """Build the file annotations GitHub renders in the Files-changed tab.

        Findings with no line number cannot be annotated — GitHub requires a line — so
        they are skipped here and reported in the summary instead. The list is ordered
        most severe first and capped at :data:`MAX_ANNOTATIONS`.

        Args:
            findings: The findings that reached GitHub.

        Returns:
            Annotation objects ready to put in ``output.annotations``.

        """
        ranked = sorted(findings, key=_rank, reverse=True)
        annotations: list[dict[str, Any]] = []
        for finding in ranked:
            annotation = _annotation(finding)
            if annotation is None:
                continue
            annotations.append(annotation)
            if len(annotations) >= MAX_ANNOTATIONS:
                break
        return annotations

    # ---------------------------------------------------------------- internals --

    def _details_url(self, pull_request: PullRequest) -> str | None:
        """Return the dashboard link for a pull request, or ``None``."""
        return dashboard_pr_url(settings.frontend_url, self._repository.id, pull_request.id)

    def _details_url_for_analysis(self, pr_analysis: PRAnalysis) -> str | None:
        """Return the dashboard link for an analysis, or ``None``."""
        return dashboard_pr_url(
            settings.frontend_url,
            self._repository.id,
            pr_analysis.pull_request_id,
        )


# ---------------------------------------------------------------------- helpers --


def _clamp(text: str, limit: int) -> str:
    """Hard-truncate rendered text to a field limit GitHub actually enforces.

    Applied after :func:`~app.services.github.markdown.sanitize`, whose ``limit`` bounds
    the *input* it keeps rather than the output it returns — see
    :data:`ANNOTATION_TITLE_HARD_LIMIT`.

    Args:
        text: Already-sanitised text.
        limit: Maximum characters GitHub will accept for the field.

    Returns:
        ``text`` unchanged when it fits, otherwise a truncated copy of exactly ``limit``
        characters ending in ``…``. The cut is nudged backwards when it would land inside
        an HTML comment, so the result never carries a dangling ``<!--``.

    """
    if len(text) <= limit:
        return text
    cut = text[: max(limit - 1, 0)]
    last_open = cut.rfind("<!--")
    if last_open > cut.rfind("-->"):
        cut = cut[:last_open]
    return cut.rstrip() + "…"


def _annotation(finding: Finding) -> dict[str, Any] | None:
    """Render one finding as a GitHub annotation, or ``None`` when it cannot be."""
    path = _normalize_path(finding.file_path)
    line = finding.line
    if not path or not isinstance(line, int) or line < 1:
        return None
    severity = _severity(finding)
    end_line = finding.end_line if isinstance(finding.end_line, int) else None
    message = sanitize(
        finding.message or finding.title or "",
        limit=ANNOTATION_MESSAGE_LIMIT,
    )
    annotation: dict[str, Any] = {
        "path": path,
        "start_line": line,
        "end_line": max(end_line, line) if end_line else line,
        "annotation_level": ANNOTATION_LEVELS[severity],
        "title": _clamp(
            sanitize(
                f"{severity.value.upper()}: {finding.title}",
                limit=ANNOTATION_TITLE_LIMIT,
                allow_newlines=False,
            ),
            ANNOTATION_TITLE_HARD_LIMIT,
        ),
        "message": message or "See the CodeLens summary comment for details.",
    }
    details = _raw_details(finding)
    if details:
        annotation["raw_details"] = details
    return annotation


def _raw_details(finding: Finding) -> str:
    """Render the expandable detail block of an annotation."""
    parts: list[str] = []
    if finding.explanation:
        parts.append(sanitize(finding.explanation, limit=ANNOTATION_DETAILS_LIMIT))
    evidence = [
        sanitize(str(item), limit=200, allow_newlines=False)
        for item in (finding.evidence or [])
        if str(item).strip()
    ]
    if evidence:
        parts.append("Evidence:\n" + "\n".join(f"- {item}" for item in evidence[:8]))
    if finding.suggested_action:
        parts.append("Suggested action: " + sanitize(finding.suggested_action, limit=600))
    confidence = finding.confidence
    if isinstance(confidence, (int, float)):
        parts.append(f"Confidence: {int(round(min(max(float(confidence), 0.0), 1.0) * 100))}%")
    return "\n\n".join(part for part in parts if part)[:ANNOTATION_DETAILS_LIMIT]


def _severity(finding: Finding) -> Severity:
    """Read a finding's severity, tolerating a raw string from a JSONB round-trip."""
    value = getattr(finding, "severity", None)
    if isinstance(value, Severity):
        return value
    try:
        return Severity(str(value).strip().lower())
    except ValueError:
        return Severity.INFO


def _rank(finding: Finding) -> tuple[int, float]:
    """Sort key placing the most severe, most confident finding first."""
    confidence = getattr(finding, "confidence", 0.0)
    try:
        weight = float(confidence)
    except (TypeError, ValueError):
        weight = 0.0
    return SEVERITY_ORDER[_severity(finding)], weight


def _normalize_path(value: Any) -> str:
    """Normalise a repository-relative path to the forward-slash form GitHub expects."""
    path = str(value or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")
