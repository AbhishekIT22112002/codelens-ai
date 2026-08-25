"""Markdown rendering for everything CodeLens writes into a pull request.

Every function in this module is **pure**: no session, no HTTP client, no clock, no
settings lookup that changes behaviour. That is deliberate — the exact bytes CodeLens
posts into somebody else's pull request are the most visible part of the product, so they
have to be unit-testable without a network, a database or a fixture repository.

Three surfaces are rendered:

* :func:`render_summary` — the pull-request summary comment (product spec section 35).
* :func:`render_finding` — one inline review comment (product spec section 34).
* :func:`render_check_summary` — the body of the "CodeLens AI" check run.

**Untrusted text.** Finding titles, messages and evidence come from an analysed repository
and from an LLM, so everything interpolated into a body passes through :func:`sanitize`,
which

1. drops control characters,
2. neutralises HTML-comment delimiters, so user text can never forge the
   ``<!-- codelens:... -->`` marker that
   :class:`~app.services.github.review.ReviewPublisher` uses to recognise its own
   comments (a forged marker would silently suppress a real finding),
3. defuses ``@mention`` autolinking, so a review cannot be turned into a notification
   cannon by a crafted symbol name, and
4. caps the length.

Whole bodies are additionally capped at :data:`GITHUB_BODY_LIMIT` by :func:`cap_body`,
which is careful never to leave a half-written HTML comment behind — a dangling ``<!--``
would swallow the rest of the comment when GitHub renders it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from app.models.enums import SEVERITY_ORDER, RiskLevel, Severity

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.models.finding import Finding
    from app.models.pr_analysis import PRAnalysis
    from app.models.repository import Repository

__all__ = [
    "DEDUPE_MARKER_PREFIX",
    "GITHUB_BODY_LIMIT",
    "MAX_EVIDENCE_ITEMS",
    "MAX_VISIBLE_FINDINGS",
    "RISK_COMPONENTS",
    "RISK_EMOJI",
    "SEVERITY_EMOJI",
    "cap_body",
    "dashboard_pr_url",
    "dedupe_marker",
    "escape_table_cell",
    "extract_dedupe_key",
    "progress_bar",
    "render_check_summary",
    "render_finding",
    "render_summary",
    "risk_emoji",
    "sanitize",
    "severity_counts",
    "severity_emoji",
]

#: GitHub rejects an issue/review comment body longer than 65536 characters. Stay just
#: under it so a truncation notice always fits.
GITHUB_BODY_LIMIT: Final[int] = 65000

#: Hidden marker prefix embedded in every inline comment body. The full marker is
#: ``<!-- codelens:{dedupe_key} -->``; see :func:`dedupe_marker`.
DEDUPE_MARKER_PREFIX: Final[str] = "<!-- codelens:"

#: Findings listed before the rest are folded into a collapsible ``<details>`` block.
MAX_VISIBLE_FINDINGS: Final[int] = 6

#: Evidence bullets rendered per finding; the rest are counted, not listed.
MAX_EVIDENCE_ITEMS: Final[int] = 8

#: Per-field character caps applied by :func:`sanitize` at each call site.
MAX_TITLE_CHARS: Final[int] = 200
MAX_MESSAGE_CHARS: Final[int] = 1500
MAX_EVIDENCE_CHARS: Final[int] = 280
MAX_ACTION_CHARS: Final[int] = 800
MAX_RECOMMENDATION_CHARS: Final[int] = 4000
MAX_PATH_CHARS: Final[int] = 200

#: Width of the bar drawn by :func:`progress_bar`.
PROGRESS_BAR_WIDTH: Final[int] = 10

#: Emoji per severity. ``HIGH`` is the red circle and ``MEDIUM`` the yellow one because
#: the product spec's worked example (section 34) uses exactly those two.
SEVERITY_EMOJI: Final[dict[Severity, str]] = {
    Severity.CRITICAL: "🚨",
    Severity.HIGH: "🔴",
    Severity.MEDIUM: "🟡",
    Severity.LOW: "🔵",
    Severity.INFO: "⚪",
}

#: Emoji per bucketed risk level.
RISK_EMOJI: Final[dict[RiskLevel, str]] = {
    RiskLevel.CRITICAL: "🚨",
    RiskLevel.HIGH: "🔴",
    RiskLevel.MEDIUM: "🟡",
    RiskLevel.LOW: "🟢",
}

#: ``(key, label)`` for each component of ``pr_analyses.risk_breakdown``, in the order the
#: breakdown table renders them. Mirrors ``app.schemas.analysis.RiskBreakdown``.
RISK_COMPONENTS: Final[tuple[tuple[str, str], ...]] = (
    ("dependency_impact", "Dependency impact"),
    ("complexity", "Complexity"),
    ("change_size", "Change size"),
    ("historical_churn", "Historical churn"),
    ("test_coverage", "Test coverage"),
    ("security", "Security"),
)

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MENTION_RE = re.compile(r"(?<![\w`/])@(?=[A-Za-z0-9])")
_MARKER_RE = re.compile(r"<!--\s*codelens:([0-9a-fA-F]{6,128})\s*-->")
_TRUNCATION_NOTICE = "\n\n_Truncated by CodeLens: this body hit GitHub's size limit._"


# ---------------------------------------------------------------------------- text --


def sanitize(value: Any, *, limit: int = MAX_MESSAGE_CHARS, allow_newlines: bool = True) -> str:
    """Make untrusted text safe to interpolate into a GitHub comment body.

    Args:
        value: Anything; ``None`` becomes an empty string.
        limit: Maximum characters kept. Longer text is cut and suffixed with ``…``.
        allow_newlines: When ``False``, newlines and tabs collapse to single spaces —
            use it for table cells, headings and check-run titles.

    Returns:
        Text with control characters removed, HTML-comment delimiters neutralised,
        ``@mention`` autolinking defused and the length capped.

    """
    text = "" if value is None else str(value)
    text = _CONTROL_RE.sub("", text)
    if not allow_newlines:
        text = " ".join(text.split())
    # Neutralise the delimiters *before* truncating, so a cut can never expose a half
    # escaped sequence, and before the mention guard, which inserts a comment of its own.
    text = text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    text = text.strip()
    if len(text) > limit:
        text = text[: max(limit - 1, 0)].rstrip() + "…"
    # An empty HTML comment renders as nothing but stops GitHub linking "@someone".
    return _MENTION_RE.sub("@<!---->", text)


def escape_table_cell(value: Any, *, limit: int = MAX_TITLE_CHARS) -> str:
    """Sanitise ``value`` for use inside a markdown table cell.

    Args:
        value: The cell content.
        limit: Maximum characters kept.

    Returns:
        Single-line text with ``|`` escaped so it cannot break out of the column.

    """
    return sanitize(value, limit=limit, allow_newlines=False).replace("|", "\\|")


def code(value: Any, *, limit: int = MAX_PATH_CHARS) -> str:
    """Render ``value`` as an inline code span with backticks neutralised.

    Args:
        value: The text to wrap, typically a path or a symbol name.
        limit: Maximum characters kept.

    Returns:
        A markdown code span, or an empty string when ``value`` is empty.

    """
    text = sanitize(value, limit=limit, allow_newlines=False).replace("`", "'")
    return f"`{text}`" if text else ""


def cap_body(body: str, limit: int = GITHUB_BODY_LIMIT) -> str:
    """Truncate a whole comment body to GitHub's size limit, with a notice.

    The cut is nudged backwards when it would land inside an HTML comment: a dangling
    ``<!--`` would comment out everything after it, including the truncation notice.

    Args:
        body: The rendered body.
        limit: Maximum characters, defaulting to :data:`GITHUB_BODY_LIMIT`.

    Returns:
        ``body`` unchanged when it fits, otherwise a truncated body ending in a notice.

    """
    if len(body) <= limit:
        return body
    head = body[: max(limit - len(_TRUNCATION_NOTICE), 0)]
    last_open = head.rfind("<!--")
    if last_open > head.rfind("-->"):
        head = head[:last_open]
    return head.rstrip() + _TRUNCATION_NOTICE


# ------------------------------------------------------------------------- markers --


def dedupe_marker(dedupe_key: str) -> str:
    """Return the hidden marker embedded in an inline comment body.

    GitHub renders HTML comments as nothing, so the marker is invisible to reviewers but
    lets a later analysis recognise a comment CodeLens already posted and skip it instead
    of duplicating it.

    Args:
        dedupe_key: ``findings.dedupe_key`` — a 64-character sha256 digest.

    Returns:
        ``"<!-- codelens:{key} -->"``, or an empty string when the key is unusable.

    """
    key = re.sub(r"[^0-9a-fA-F]", "", str(dedupe_key or ""))[:128]
    return f"{DEDUPE_MARKER_PREFIX}{key} -->" if len(key) >= 6 else ""


def extract_dedupe_key(body: str | None) -> str | None:
    """Return the dedupe key embedded in a comment body, if any.

    Args:
        body: A GitHub comment body.

    Returns:
        The lowercase dedupe key, or ``None`` when the body carries no CodeLens marker.

    """
    if not body:
        return None
    match = _MARKER_RE.search(body)
    return match.group(1).lower() if match else None


# -------------------------------------------------------------------------- badges --


def severity_emoji(severity: Any) -> str:
    """Return the emoji used for a finding severity.

    Args:
        severity: A :class:`~app.models.enums.Severity` member or its string value.

    Returns:
        A single emoji; the ``info`` emoji for anything unrecognised.

    """
    return SEVERITY_EMOJI[_as_severity(severity)]


def risk_emoji(level: Any) -> str:
    """Return the emoji used for a bucketed risk level.

    Args:
        level: A :class:`~app.models.enums.RiskLevel` member or its string value.

    Returns:
        A single emoji; a neutral marker when the level is unknown.

    """
    resolved = _as_risk_level(level)
    return RISK_EMOJI[resolved] if resolved is not None else "⚪"


def progress_bar(score: float | None, width: int = PROGRESS_BAR_WIDTH) -> str:
    """Draw a ``0..100`` score as a fixed-width block bar.

    Args:
        score: The score, clamped into ``0..100``. ``None`` renders an empty bar.
        width: Number of blocks.

    Returns:
        A string of ``width`` block characters, e.g. ``"████████░░"``.

    """
    slots = max(int(width), 1)
    if score is None:
        return "░" * slots
    clamped = min(max(float(score), 0.0), 100.0)
    filled = int(round(clamped / 100.0 * slots))
    return "█" * filled + "░" * (slots - filled)


def severity_counts(findings: Iterable[Finding]) -> dict[Severity, int]:
    """Tally findings by severity.

    Args:
        findings: Any iterable of findings.

    Returns:
        A dict keyed by every :class:`~app.models.enums.Severity` member, most severe
        first, including the zeroes so callers can render a stable badge row.

    """
    counts: dict[Severity, int] = {severity: 0 for severity in _SEVERITIES_DESC}
    for finding in findings:
        counts[_as_severity(getattr(finding, "severity", None))] += 1
    return counts


def dashboard_pr_url(
    frontend_url: str | None,
    repository_id: Any,
    pull_request_id: Any,
) -> str | None:
    """Build the dashboard deep link for one pull-request analysis.

    Kept here so the route shape lives in exactly one place; the base URL always comes
    from ``settings.frontend_url`` (build contract section 13.1 — no hardcoded hosts).

    Args:
        frontend_url: Base URL of the dashboard, or ``None``/empty to disable the link.
        repository_id: The CodeLens repository id.
        pull_request_id: The CodeLens pull-request id.

    Returns:
        An absolute URL, or ``None`` when no base URL is configured.

    """
    base = str(frontend_url or "").strip().rstrip("/")
    if not base or not repository_id or not pull_request_id:
        return None
    return f"{base}/repositories/{repository_id}/pull-requests/{pull_request_id}"


# ------------------------------------------------------------------------ findings --


def render_finding(finding: Finding) -> str:
    """Render one finding as an inline review comment body (product spec section 34).

    The body ends with the hidden ``<!-- codelens:{dedupe_key} -->`` marker, which is how
    :class:`~app.services.github.review.ReviewPublisher` recognises its own comments on a
    re-analysis and refuses to post the same thing twice.

    Args:
        finding: The finding to render.

    Returns:
        Markdown, capped at :data:`GITHUB_BODY_LIMIT`.

    """
    severity = _as_severity(getattr(finding, "severity", None))
    title = sanitize(getattr(finding, "title", ""), limit=MAX_TITLE_CHARS, allow_newlines=False)
    lines: list[str] = [
        f"{SEVERITY_EMOJI[severity]} **{severity.value.upper()} — {title or 'Finding'}**",
        "",
    ]

    message = sanitize(getattr(finding, "message", ""), limit=MAX_MESSAGE_CHARS)
    if message:
        lines += [message, ""]

    explanation = sanitize(getattr(finding, "explanation", None), limit=MAX_MESSAGE_CHARS)
    if explanation and explanation != message:
        lines += [explanation, ""]

    lines += _evidence_block(getattr(finding, "evidence", None))

    action = sanitize(getattr(finding, "suggested_action", None), limit=MAX_ACTION_CHARS)
    if action:
        lines += ["**Suggested action**", "", action, ""]

    tests = _string_items(getattr(finding, "suggested_tests", None))
    if tests:
        lines.append("**Suggested tests**")
        lines.append("")
        lines += [
            f"- {code(test, limit=MAX_EVIDENCE_CHARS)}" for test in tests[:MAX_EVIDENCE_ITEMS]
        ]
        lines.append("")

    lines.append(f"<sub>{_provenance(finding)}</sub>")
    marker = dedupe_marker(str(getattr(finding, "dedupe_key", "") or ""))
    if marker:
        lines += ["", marker]
    return cap_body("\n".join(lines).rstrip() + "\n")


# ------------------------------------------------------------------------- summary --


def render_summary(
    pr_analysis: PRAnalysis,
    findings: Sequence[Finding],
    repository: Repository | None = None,
    dashboard_url: str | None = None,
    *,
    demoted: Sequence[Finding] = (),
) -> str:
    """Render the pull-request summary comment (product spec section 35).

    Args:
        pr_analysis: The completed analysis; ``risk_breakdown`` and ``signals`` are read
            as plain mappings so a partially-filled analysis still renders.
        findings: Every finding worth showing — the full report, including any the
            publisher skipped because they were already posted inline.
        repository: The analysed repository, used for the footer. Optional.
        dashboard_url: Deep link to the analysis in the CodeLens dashboard. Optional;
            build it with :func:`dashboard_pr_url`.
        demoted: Findings that could not be commented on inline because their line is not
            part of the diff. They are rendered in full inside a collapsible block —
            GitHub rejects an entire review if one comment position is invalid, so this
            is where those findings land instead of being lost.

    Returns:
        Markdown, capped at :data:`GITHUB_BODY_LIMIT`.

    """
    lines: list[str] = ["## CodeLens Analysis", "", _risk_line(pr_analysis), ""]
    lines += _breakdown_table(_mapping(getattr(pr_analysis, "risk_breakdown", None)))
    lines += _changes_section(pr_analysis)
    lines += _impact_section(pr_analysis)
    lines += _findings_section(findings)
    lines += _demoted_section(demoted)
    lines += _recommendation_section(pr_analysis, findings)
    lines += _footer(pr_analysis, repository, dashboard_url)
    return cap_body("\n".join(lines).rstrip() + "\n")


def render_check_summary(
    pr_analysis: PRAnalysis,
    findings: Sequence[Finding],
    *,
    repository: Repository | None = None,
    dashboard_url: str | None = None,
) -> str:
    """Render the body of the "CodeLens AI" check run (product spec section 34).

    Deliberately terser than :func:`render_summary`: the check-run panel is a glance, the
    PR comment is the report.

    Args:
        pr_analysis: The completed analysis.
        findings: The findings that reached GitHub.
        repository: The analysed repository, used for the footer. Optional.
        dashboard_url: Deep link into the dashboard. Optional.

    Returns:
        Markdown, capped at :data:`GITHUB_BODY_LIMIT`.

    """
    lines: list[str] = [_risk_line(pr_analysis), ""]
    lines += [
        f"- **Files changed:** {_int(pr_analysis, 'files_changed')}",
        f"- **Symbols changed:** {_int(pr_analysis, 'symbols_changed')}",
        f"- **Symbols affected:** {_int(pr_analysis, 'symbols_affected')}",
        f"- **Blast radius:** {_int(pr_analysis, 'blast_radius')}",
        f"- **Potential issues:** {len(findings)}",
        "",
    ]
    badges = _severity_badges(findings)
    if badges:
        lines += [badges, ""]
    lines += _findings_section(findings, heading="Findings")
    lines += _footer(pr_analysis, repository, dashboard_url)
    return cap_body("\n".join(lines).rstrip() + "\n")


# ------------------------------------------------------------------------ sections --


def _risk_line(pr_analysis: PRAnalysis) -> str:
    """Render the one-line risk verdict with its emoji and bar."""
    score = _float_or_none(getattr(pr_analysis, "risk_score", None))
    level = _as_risk_level(getattr(pr_analysis, "risk_level", None))
    if score is None and level is None:
        return "⚪ **Risk: not scored** — the analysis did not produce a risk score."
    label = level.value.upper() if level is not None else "UNKNOWN"
    emoji = RISK_EMOJI[level] if level is not None else "⚪"
    if score is None:
        return f"{emoji} **Risk: {label}**"
    return f"{emoji} **Risk: {label}** — {_score(score)}/100 `{progress_bar(score)}`"


def _breakdown_table(breakdown: Mapping[str, Any]) -> list[str]:
    """Render the weighted risk-component table, or nothing when it is empty."""
    weights = _mapping(breakdown.get("weights"))
    explanations = _mapping(breakdown.get("explanations"))
    rows: list[str] = []
    for key, label in RISK_COMPONENTS:
        value = _float_or_none(breakdown.get(key))
        if value is None:
            continue
        weight = _float_or_none(weights.get(key))
        weight_cell = f"{weight:.2f}" if weight is not None else "—"
        why = escape_table_cell(explanations.get(key, ""), limit=MAX_EVIDENCE_CHARS) or "—"
        rows.append(f"| {label} | {_score(value)} | {weight_cell} | {why} |")
    if not rows:
        return []
    return [
        "<details><summary><b>Risk breakdown</b></summary>",
        "",
        "| Component | Score | Weight | Why |",
        "|---|---:|---:|---|",
        *rows,
        "",
        "</details>",
        "",
    ]


def _changes_section(pr_analysis: PRAnalysis) -> list[str]:
    """Render the "Changes" bullets from the analysis counters and signals."""
    signals = _mapping(getattr(pr_analysis, "signals", None))
    added = _int_value(signals.get("lines_added"))
    removed = _int_value(signals.get("lines_removed"))
    files = _int(pr_analysis, "files_changed") or _int_value(signals.get("files_changed"))
    symbols = _int(pr_analysis, "symbols_changed") or _int_value(signals.get("symbols_changed"))
    bullets = [f"- **{files}** files changed (+{added} / -{removed})"]
    if symbols:
        bullets.append(f"- **{symbols}** symbols changed")
    signature_changes = _string_items(signals.get("signature_changes"), key="qualified_name")
    if signature_changes:
        listed = ", ".join(code(name) for name in signature_changes[:5])
        suffix = "" if len(signature_changes) <= 5 else f" (+{len(signature_changes) - 5} more)"
        bullets.append(
            f"- **{len(signature_changes)}** public signatures changed: {listed}{suffix}"
        )
    deleted = _string_items(signals.get("deleted_public_symbols"))
    if deleted:
        listed = ", ".join(code(name) for name in deleted[:5])
        suffix = "" if len(deleted) <= 5 else f" (+{len(deleted) - 5} more)"
        bullets.append(f"- **{len(deleted)}** public symbols deleted: {listed}{suffix}")
    return ["### Changes", "", *bullets, ""]


def _impact_section(pr_analysis: PRAnalysis) -> list[str]:
    """Render the "Impact" bullets — the blast radius of the change."""
    bullets = [
        f"- **{_int(pr_analysis, 'symbols_affected')}** symbols affected",
        f"- **{_int(pr_analysis, 'apis_affected')}** API endpoints affected",
        f"- **{_int(pr_analysis, 'tests_affected')}** tests affected",
    ]
    blast_radius = _int(pr_analysis, "blast_radius")
    if blast_radius:
        bullets.append(f"- **{blast_radius}** total blast radius")
    return ["### Impact", "", *bullets, ""]


def _findings_section(findings: Sequence[Finding], *, heading: str = "Findings") -> list[str]:
    """Render the findings list, folding the tail into a ``<details>`` block."""
    if not findings:
        return [
            f"### {heading}",
            "",
            "_No findings cleared the confidence and severity gates._",
            "",
        ]
    ranked = sorted(findings, key=_rank, reverse=True)
    lines: list[str] = [f"### {heading}", "", _severity_badges(ranked), ""]
    visible = ranked[:MAX_VISIBLE_FINDINGS]
    hidden = ranked[MAX_VISIBLE_FINDINGS:]
    lines += [_finding_bullet(finding) for finding in visible]
    if hidden:
        lines += [
            "",
            f"<details><summary>{len(hidden)} more finding(s)</summary>",
            "",
            *[_finding_bullet(finding) for finding in hidden],
            "",
            "</details>",
        ]
    lines.append("")
    return lines


def _demoted_section(demoted: Sequence[Finding]) -> list[str]:
    """Render findings that could not be posted inline, in a collapsible block."""
    if not demoted:
        return []
    ranked = sorted(demoted, key=_rank, reverse=True)
    lines: list[str] = [
        f"<details><summary><b>{len(ranked)} finding(s) outside this diff</b>"
        " — reported here because GitHub only accepts inline comments on changed lines"
        "</summary>",
        "",
    ]
    for finding in ranked:
        lines.append(_finding_bullet(finding))
        message = sanitize(getattr(finding, "message", ""), limit=MAX_EVIDENCE_CHARS)
        if message:
            lines.append(f"  {message}")
        action = sanitize(getattr(finding, "suggested_action", None), limit=MAX_EVIDENCE_CHARS)
        if action:
            lines.append(f"  _Suggested action:_ {action}")
        lines.append("")
    lines += ["</details>", ""]
    return lines


def _recommendation_section(pr_analysis: PRAnalysis, findings: Sequence[Finding]) -> list[str]:
    """Render the recommendation, preferring the generated summary when there is one."""
    generated = sanitize(
        getattr(pr_analysis, "summary_markdown", None),
        limit=MAX_RECOMMENDATION_CHARS,
    )
    text = generated or _deterministic_recommendation(pr_analysis, findings)
    return ["### Recommendation", "", text, ""]


def _deterministic_recommendation(pr_analysis: PRAnalysis, findings: Sequence[Finding]) -> str:
    """Derive a recommendation from the findings alone, with no model involved."""
    ranked = sorted(findings, key=_rank, reverse=True)
    blocking = [f for f in ranked if _as_severity(getattr(f, "severity", None)) in _URGENT]
    if blocking:
        titles = ", ".join(
            code(getattr(finding, "title", "") or "finding", limit=MAX_TITLE_CHARS)
            for finding in blocking[:3]
        )
        plural = "s" if len(blocking) > 1 else ""
        return (
            f"Resolve the {len(blocking)} high-severity finding{plural} before merging: {titles}."
        )
    signals = _mapping(getattr(pr_analysis, "signals", None))
    missing_tests = _string_items(signals.get("missing_test_symbols"))
    if missing_tests:
        listed = ", ".join(code(name) for name in missing_tests[:3])
        return f"Add regression tests covering {listed} before merging."
    if ranked:
        return (
            f"{len(ranked)} lower-severity finding(s) are worth a look, "
            "but nothing here blocks the merge."
        )
    return "No blocking issues found. Normal review applies."


def _footer(
    pr_analysis: PRAnalysis,
    repository: Repository | None,
    dashboard_url: str | None,
) -> list[str]:
    """Render the trailing provenance line."""
    parts: list[str] = []
    link = str(dashboard_url or "").strip()
    if link:
        parts.append(f"[View the full analysis in CodeLens]({sanitize(link, limit=500)})")
    if repository is not None:
        full_name = sanitize(getattr(repository, "full_name", ""), limit=MAX_PATH_CHARS)
        if full_name:
            parts.append(code(full_name))
    head = _short_sha(getattr(pr_analysis, "head_sha", None))
    base = _short_sha(getattr(pr_analysis, "base_sha", None))
    if head:
        parts.append(f"head {code(head)}" + (f" vs base {code(base)}" if base else ""))
    if not parts:
        return []
    return ["---", f"<sub>{' · '.join(parts)}</sub>"]


# ------------------------------------------------------------------------- helpers --


def _finding_bullet(finding: Finding) -> str:
    """Render one finding as a single summary bullet."""
    severity = _as_severity(getattr(finding, "severity", None))
    title = escape_table_cell(getattr(finding, "title", "") or "Finding")
    location = _location(finding)
    suffix = f" — {location}" if location else ""
    return f"- {SEVERITY_EMOJI[severity]} **{title}**{suffix}"


def _location(finding: Finding) -> str:
    """Render ``path:line`` as an inline code span, or an empty string."""
    path = _normalize_path(getattr(finding, "file_path", ""))
    if not path:
        return ""
    line = getattr(finding, "line", None)
    return code(f"{path}:{line}") if isinstance(line, int) and line > 0 else code(path)


def _severity_badges(findings: Sequence[Finding]) -> str:
    """Render the ``🚨 1 Critical · 🔴 2 High`` tally, omitting empty buckets."""
    counts = severity_counts(findings)
    parts = [
        f"{SEVERITY_EMOJI[severity]} {count} {severity.value.title()}"
        for severity, count in counts.items()
        if count
    ]
    return " · ".join(parts)


def _evidence_block(evidence: Any) -> list[str]:
    """Render the evidence bullet list required by ADR-0009."""
    items = _string_items(evidence)
    if not items:
        return []
    lines = ["**Evidence**", ""]
    lines += [
        f"- {sanitize(item, limit=MAX_EVIDENCE_CHARS, allow_newlines=False)}"
        for item in items[:MAX_EVIDENCE_ITEMS]
    ]
    remaining = len(items) - MAX_EVIDENCE_ITEMS
    if remaining > 0:
        lines.append(f"- _and {remaining} more_")
    lines.append("")
    return lines


def _provenance(finding: Finding) -> str:
    """Render the trailing ``category · Confidence: 96%`` line of an inline comment."""
    parts = ["CodeLens"]
    category = getattr(finding, "category", None)
    category_value = getattr(category, "value", category)
    if category_value:
        parts.append(str(category_value).replace("_", " "))
    rule_id = sanitize(getattr(finding, "rule_id", None), limit=64, allow_newlines=False)
    if rule_id:
        parts.append(rule_id)
    confidence = _float_or_none(getattr(finding, "confidence", None))
    if confidence is not None:
        parts.append(f"Confidence: {int(round(min(max(confidence, 0.0), 1.0) * 100))}%")
    return " · ".join(parts)


def _rank(finding: Finding) -> tuple[int, float]:
    """Sort key placing the most severe, most confident finding first."""
    severity = _as_severity(getattr(finding, "severity", None))
    confidence = _float_or_none(getattr(finding, "confidence", None)) or 0.0
    return SEVERITY_ORDER[severity], confidence


def _as_severity(value: Any) -> Severity:
    """Coerce anything to a :class:`Severity`, defaulting to ``INFO``."""
    if isinstance(value, Severity):
        return value
    try:
        return Severity(str(value).strip().lower())
    except ValueError:
        return Severity.INFO


def _as_risk_level(value: Any) -> RiskLevel | None:
    """Coerce anything to a :class:`RiskLevel`, or ``None`` when unrecognised."""
    if isinstance(value, RiskLevel):
        return value
    if value is None:
        return None
    try:
        return RiskLevel(str(value).strip().lower())
    except ValueError:
        return None


def _mapping(value: Any) -> Mapping[str, Any]:
    """Return ``value`` when it is a mapping, otherwise an empty one."""
    return value if isinstance(value, Mapping) else {}


def _float_or_none(value: Any) -> float | None:
    """Parse a float, returning ``None`` for anything unparseable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int_value(value: Any) -> int:
    """Parse an int, returning ``0`` for anything unparseable."""
    parsed = _float_or_none(value)
    return int(parsed) if parsed is not None else 0


def _int(obj: Any, attribute: str) -> int:
    """Read an integer attribute defensively."""
    return _int_value(getattr(obj, attribute, 0))


def _score(value: float | None) -> str:
    """Render a ``0..100`` score without a decimal point."""
    return "n/a" if value is None else str(int(round(min(max(value, 0.0), 100.0))))


def _short_sha(value: Any) -> str:
    """Abbreviate a commit sha to seven characters."""
    text = re.sub(r"[^0-9a-fA-F]", "", str(value or ""))
    return text[:7]


def _normalize_path(value: Any) -> str:
    """Normalise a repository-relative path to forward slashes with no ``./`` prefix."""
    path = str(value or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def _string_items(value: Any, *, key: str | None = None) -> list[str]:
    """Flatten a JSONB list into readable strings.

    Evidence and ``signature_changes`` are stored as lists of either strings or objects;
    both shapes have to render, because the producer changed once already.

    Args:
        value: The stored list, or anything else.
        key: When items are mappings, prefer this key before falling back to a
            best-effort rendering of the mapping.

    Returns:
        A list of non-empty strings.

    """
    if not isinstance(value, (list, tuple)):
        return []
    items: list[str] = []
    for entry in value:
        if isinstance(entry, Mapping):
            candidate = entry.get(key) if key else None
            if not candidate:
                candidate = entry.get("qualified_name") or entry.get("text") or entry.get("name")
            if not candidate:
                candidate = ", ".join(f"{k}={v}" for k, v in list(entry.items())[:4])
            text = str(candidate or "").strip()
        else:
            text = str(entry or "").strip()
        if text:
            items.append(text)
    return items


#: Severities in descending order, used to keep badge rows stable.
_SEVERITIES_DESC: Final[tuple[Severity, ...]] = tuple(
    sorted(Severity, key=lambda s: SEVERITY_ORDER[s], reverse=True)
)

#: Severities that make :func:`_deterministic_recommendation` ask for a fix before merge.
_URGENT: Final[frozenset[Severity]] = frozenset({Severity.CRITICAL, Severity.HIGH})
