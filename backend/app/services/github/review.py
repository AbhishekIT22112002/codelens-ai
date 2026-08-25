"""Publishing the CodeLens review — one summary plus validated inline comments.

Everything here exists to get two things right.

**One review, not N comments.** ``POST /pulls/{n}/reviews`` with ``event="COMMENT"``
submits the summary body and every inline comment as a single review: one timeline entry,
one notification, one thing for the author to read. Posting comments individually would
produce a wall of notifications, which is the exact "noisy bot" failure mode the product
exists to avoid (ADR-0009). CodeLens never sends ``REQUEST_CHANGES`` — it advises, it does
not block.

**GitHub rejects the whole review if one comment position is invalid.** This is the failure
mode that matters, and it is easy to hit: a finding can legitimately point at a line the
pull request did not touch (a caller that was *not* updated is exactly the kind of thing
CodeLens is built to notice), and GitHub will not accept a comment there. It does not
reject that one comment — it returns 422 and drops the entire review, summary included.

So :meth:`ReviewPublisher.publish` validates first: it fetches the pull request's files,
parses each patch with :func:`codelens_analyzer.git.diff.parse_unified_patch`, and keeps a
comment inline only when its line is in the added-lines set for that file. Everything else
is **demoted** into the summary body, where it is still reported in full. Belt and braces:
if GitHub rejects the review anyway (a push landing between the two calls, say), the
summary is re-posted as a plain issue comment so the analysis is never silently lost.

**Update, do not duplicate.** Every inline comment body carries a hidden
``<!-- codelens:{dedupe_key} -->`` marker. Before posting, existing review comments are
scanned for those markers and any finding already on the pull request is skipped, so
re-analysing after a push adds what is new instead of repeating what is there.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from app.core.config import settings
from app.core.errors import ExternalServiceError
from app.core.logging import get_logger
from app.core.metrics import record_finding
from app.models.enums import SEVERITY_ORDER, Severity
from app.services.github.markdown import (
    cap_body,
    dashboard_pr_url,
    extract_dedupe_key,
    render_finding,
    render_summary,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.models.finding import Finding
    from app.models.pr_analysis import PRAnalysis
    from app.models.pull_request import PullRequest
    from app.models.repository import Repository
    from app.services.github.client import GitHubClient

try:  # pragma: no cover - the analyzer is installed in every real deployment
    from codelens_analyzer.git.diff import parse_unified_patch

    PATCH_PARSER_AVAILABLE = True
except ImportError:  # pragma: no cover - keeps this module importable standalone
    PATCH_PARSER_AVAILABLE = False

    def parse_unified_patch(patch: str) -> tuple[set[int], set[int]]:
        """Stand-in used when the analyzer is absent; reports no changed lines."""
        return set(), set()


__all__ = ["PATCH_PARSER_AVAILABLE", "REVIEW_EVENT", "PublishResult", "ReviewPublisher"]

logger = get_logger(__name__)

#: The only review event CodeLens ever submits.
REVIEW_EVENT: Final[str] = "COMMENT"

#: Comment side. ``RIGHT`` is the head revision — the code as it will be after merging.
COMMENT_SIDE: Final[str] = "RIGHT"


@dataclass(slots=True)
class PublishResult:
    """What one call to :meth:`ReviewPublisher.publish` actually did.

    Attributes:
        review_id: GitHub's review id, or ``None`` when no review was created (the
            fallback issue comment, or a total failure).
        posted: Inline comments accepted by GitHub.
        skipped: Findings already present on the pull request from an earlier analysis,
            recognised by their hidden dedupe marker.
        demoted: Findings reported in the summary body instead of inline — their line is
            not part of the diff, or the inline-comment cap was reached.
        errors: Human-readable, already-redacted failures worth surfacing on the analysis
            row. A non-empty list does not mean nothing was published.
        comment_ids: ``dedupe_key -> GitHub comment id`` for the comments that were
            posted, so the caller can persist ``findings.github_comment_id``. Resolved by
            re-reading the review comments after posting, because the review response does
            not include per-comment ids.

    """

    review_id: int | None = None
    posted: int = 0
    skipped: int = 0
    demoted: int = 0
    errors: list[str] = field(default_factory=list)
    comment_ids: dict[str, int] = field(default_factory=dict)

    @property
    def published(self) -> bool:
        """Return ``True`` when something reached the pull request."""
        return self.review_id is not None or self.posted > 0


class ReviewPublisher:
    """Publishes one CodeLens review onto a pull request.

    Args:
        client: A :class:`~app.services.github.client.GitHubClient` authenticated for the
            installation that covers ``repository``.
        repository: The repository being reviewed. Supplies the owner/name pair and the
            dashboard link; nothing here writes to the database — the caller persists
            :class:`PublishResult`.

    """

    def __init__(self, client: GitHubClient, repository: Repository) -> None:
        self._client = client
        self._repository = repository
        self._owner = repository.owner
        self._name = repository.name
        self._max_inline = max(int(settings.max_inline_comments), 0)

    # ---------------------------------------------------------------- publish --

    def publish(
        self,
        pull_request: PullRequest,
        pr_analysis: PRAnalysis,
        findings: Sequence[Finding],
    ) -> PublishResult:
        """Post the summary and every valid inline comment as one review.

        Args:
            pull_request: The pull request to review.
            pr_analysis: The completed analysis, rendered into the summary body.
            findings: The findings that passed the filter pipeline (ADR-0009). They are
                partitioned here into *skipped* (already posted), *inline* (their line is
                in the diff) and *demoted* (reported in the summary body).

        Returns:
            A :class:`PublishResult` describing what happened. This method does not raise
            on an upstream failure: publishing is the last step of an analysis that is
            already persisted, so a GitHub outage is recorded in ``errors`` rather than
            thrown away along with the analysis.

        """
        result = PublishResult()
        candidates = [finding for finding in findings if finding is not None]
        number = int(pull_request.number)

        changed_lines = self._changed_lines(number, result)
        already_posted = self._existing_markers(number, result)

        inline: list[Finding] = []
        demoted: list[Finding] = []
        for finding in sorted(candidates, key=_rank, reverse=True):
            key = str(finding.dedupe_key or "").lower()
            if key and key in already_posted:
                result.skipped += 1
                continue
            if len(inline) < self._max_inline and _is_commentable(finding, changed_lines):
                inline.append(finding)
            else:
                demoted.append(finding)
        result.demoted = len(demoted)

        dashboard_url = dashboard_pr_url(
            settings.frontend_url,
            self._repository.id,
            pull_request.id,
        )
        body = render_summary(
            pr_analysis,
            candidates,
            self._repository,
            dashboard_url,
            demoted=demoted,
        )
        comments = [_comment_payload(finding) for finding in inline]

        logger.info(
            "review_publish_planned",
            repository=self._repository.full_name,
            number=number,
            findings=len(candidates),
            inline=len(comments),
            demoted=result.demoted,
            skipped=result.skipped,
            files_with_diff=len(changed_lines),
        )

        try:
            review = self._client.create_review(
                self._owner,
                self._name,
                number,
                body=body,
                event=REVIEW_EVENT,
                comments=comments,
                commit_id=pull_request.head_sha or None,
            )
        except ExternalServiceError as exc:
            logger.warning(
                "review_rejected",
                repository=self._repository.full_name,
                number=number,
                inline=len(comments),
                error=str(exc),
                code=exc.code,
            )
            result.errors.append(str(exc))
            return self._fallback_comment(
                pull_request,
                pr_analysis,
                candidates,
                inline + demoted,
                dashboard_url,
                result,
            )

        result.review_id = int(review.get("id") or 0) or None
        result.posted = len(comments)
        for finding in inline + demoted:
            record_finding(_severity(finding).value, _source(finding))
        if comments:
            self._resolve_comment_ids(number, inline, result)

        logger.info(
            "review_published",
            repository=self._repository.full_name,
            number=number,
            review_id=result.review_id,
            posted=result.posted,
            demoted=result.demoted,
            skipped=result.skipped,
            resolved_comment_ids=len(result.comment_ids),
        )
        return result

    # ------------------------------------------------------------ diff scoping --

    def changed_lines(self, number: int) -> dict[str, set[int]]:
        """Return the lines of each changed file that a comment may target.

        Args:
            number: Pull-request number.

        Returns:
            ``{path: {line, ...}}`` of **added** lines on the head side, taken from the
            unified patch of each file GitHub reports. Only added lines are offered:
            ADR-0009 already requires a finding to land on a line the pull request
            touched, and restricting to additions means a valid position is never in
            doubt. Files with no patch (binary, or a diff GitHub judged too large) simply
            contribute nothing, which demotes their findings. When the analyzer package
            is not installed at all, this returns ``{}`` and logs an error: every finding
            is then demoted rather than mis-anchored.

        Raises:
            ExternalServiceError: Propagated from the files request.

        """
        if not PATCH_PARSER_AVAILABLE:
            # Losing inline comments entirely is too big a degradation to happen quietly:
            # without the analyzer there is no way to tell which lines the diff covers, so
            # every finding is demoted into the summary. Loud, not silent.
            logger.error(
                "patch_parser_unavailable",
                repository=self._repository.full_name,
                number=int(number),
                detail="codelens_analyzer is not installed; inline comments are disabled",
            )
            return {}
        result: dict[str, set[int]] = {}
        for entry in self._client.get_pr_files(self._owner, self._name, number):
            path = _normalize_path(entry.get("filename"))
            patch = entry.get("patch")
            if not path or not isinstance(patch, str) or not patch:
                continue
            added, _removed = parse_unified_patch(patch)
            if added:
                result.setdefault(path, set()).update(added)
        return result

    def _changed_lines(self, number: int, result: PublishResult) -> dict[str, set[int]]:
        """Call :meth:`changed_lines`, degrading to "nothing is commentable" on failure."""
        try:
            return self.changed_lines(number)
        except ExternalServiceError as exc:
            logger.warning(
                "review_changed_lines_unavailable",
                repository=self._repository.full_name,
                number=number,
                error=str(exc),
            )
            result.errors.append(f"Could not read the pull request diff: {exc}")
            return {}

    # -------------------------------------------------------------- dedupe --

    def existing_markers(self, number: int) -> set[str]:
        """Return the dedupe keys of CodeLens comments already on the pull request.

        Args:
            number: Pull-request number.

        Returns:
            Lowercase dedupe keys read from the hidden
            ``<!-- codelens:{dedupe_key} -->`` markers in existing review comments.

        Raises:
            ExternalServiceError: Propagated from the comments request.

        """
        markers: set[str] = set()
        for comment in self._client.list_review_comments(self._owner, self._name, number):
            key = extract_dedupe_key(str(comment.get("body") or ""))
            if key:
                markers.add(key)
        return markers

    def _existing_markers(self, number: int, result: PublishResult) -> set[str]:
        """Call :meth:`existing_markers`, degrading to "nothing posted yet" on failure.

        Failing open here is the right trade: the cost is a possible duplicate comment,
        whereas failing closed would suppress every finding on the pull request.
        """
        try:
            return self.existing_markers(number)
        except ExternalServiceError as exc:
            logger.warning(
                "review_existing_comments_unavailable",
                repository=self._repository.full_name,
                number=number,
                error=str(exc),
            )
            result.errors.append(f"Could not read existing review comments: {exc}")
            return set()

    def _resolve_comment_ids(
        self,
        number: int,
        inline: Sequence[Finding],
        result: PublishResult,
    ) -> None:
        """Map each posted finding to its GitHub comment id, best effort.

        The review response carries the review id but not the ids of the comments inside
        it, so the comments are re-read and matched on their dedupe marker. Purely for
        bookkeeping: a failure here costs a stored id, not a published comment.
        """
        wanted = {str(finding.dedupe_key or "").lower() for finding in inline}
        wanted.discard("")
        if not wanted:
            return
        try:
            comments = self._client.list_review_comments(self._owner, self._name, number)
        except ExternalServiceError as exc:
            logger.info(
                "review_comment_ids_unresolved",
                repository=self._repository.full_name,
                number=number,
                error=str(exc),
            )
            return
        for comment in comments:
            key = extract_dedupe_key(str(comment.get("body") or ""))
            comment_id = comment.get("id")
            if key in wanted and isinstance(comment_id, int):
                result.comment_ids[key] = comment_id

    # ------------------------------------------------------------- fallback --

    def _fallback_comment(
        self,
        pull_request: PullRequest,
        pr_analysis: PRAnalysis,
        candidates: Sequence[Finding],
        all_demoted: Sequence[Finding],
        dashboard_url: str | None,
        result: PublishResult,
    ) -> PublishResult:
        """Post the summary as a plain comment after a review was rejected.

        Re-rendered with *every* finding demoted, since none of them made it inline. The
        author still gets the whole report; only the line anchoring is lost.
        """
        result.posted = 0
        result.review_id = None
        result.demoted = len(all_demoted)
        body = render_summary(
            pr_analysis,
            candidates,
            self._repository,
            dashboard_url,
            demoted=all_demoted,
        )
        try:
            comment = self._client.create_issue_comment(
                self._owner,
                self._name,
                int(pull_request.number),
                cap_body(body),
            )
        except ExternalServiceError as exc:
            logger.error(
                "review_fallback_failed",
                repository=self._repository.full_name,
                number=int(pull_request.number),
                error=str(exc),
            )
            result.errors.append(f"Could not post the summary comment: {exc}")
            return result

        for finding in all_demoted:
            record_finding(_severity(finding).value, _source(finding))
        logger.info(
            "review_fallback_comment_posted",
            repository=self._repository.full_name,
            number=int(pull_request.number),
            comment_id=comment.get("id"),
            demoted=result.demoted,
        )
        return result


# ---------------------------------------------------------------------- helpers --


def _comment_payload(finding: Finding) -> dict[str, Any]:
    """Render one finding as an inline review-comment object."""
    return {
        "path": _normalize_path(finding.file_path),
        "line": int(finding.line or 0),
        "side": COMMENT_SIDE,
        "body": cap_body(render_finding(finding)),
    }


def _is_commentable(finding: Finding, changed_lines: Mapping[str, set[int]]) -> bool:
    """Return ``True`` when GitHub will accept an inline comment at this position."""
    line = finding.line
    if not isinstance(line, int) or line < 1:
        return False
    path = _normalize_path(finding.file_path)
    if not path:
        return False
    return line in changed_lines.get(path, frozenset())


def _severity(finding: Finding) -> Severity:
    """Read a finding's severity, tolerating a raw string from a JSONB round-trip."""
    value = getattr(finding, "severity", None)
    if isinstance(value, Severity):
        return value
    try:
        return Severity(str(value).strip().lower())
    except ValueError:
        return Severity.INFO


def _source(finding: Finding) -> str:
    """Read a finding's source as a metric label."""
    value = getattr(finding, "source", None)
    return str(getattr(value, "value", value) or "unknown")


def _rank(finding: Finding) -> tuple[int, float]:
    """Sort key placing the most severe, most confident finding first."""
    try:
        confidence = float(getattr(finding, "confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    return SEVERITY_ORDER[_severity(finding)], confidence


def _normalize_path(value: Any) -> str:
    """Normalise a repository-relative path to the forward-slash form GitHub expects."""
    path = str(value or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")
