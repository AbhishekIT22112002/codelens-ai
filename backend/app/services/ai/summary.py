"""The pull-request summary — the one piece of output that is never allowed to be absent.

Every other LLM output in CodeLens is optional. Findings can come back empty and that is
a correct answer; test suggestions are a nicety. The summary is different: it is the body
of the comment CodeLens posts on the pull request (product spec §35), and a review bot
that posts a risk score with no explanation of what it looked at is worse than one that
says nothing at all.

So :func:`generate_pr_summary` has no failure mode. It asks the model first, because a
model writes a better paragraph than a template does. If the provider is unreachable, or
returns prose too short to be a summary, or raises, the function falls back to
:func:`deterministic_pr_summary` — the same three sections, built purely from the signals
the deterministic analysis already produced. The reviewer cannot tell which path ran
except by the absence of narrative flourish, and the numbers are identical either way,
because both come from the same place (ADR-0008).

The section structure — ``## Summary`` / ``## Impact`` / ``## Review focus`` — is fixed by
``prompts.SUMMARY_INSTRUCTION``, so the LLM path and the fallback path produce
interchangeable markdown. That output lands in ``pr_analyses.summary_markdown`` and is
rendered by :func:`app.services.github.markdown.render_summary`, which supplies the risk
line, the breakdown table and the findings list around it. This module writes the prose,
not the report.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Final

from app.core.logging import get_logger
from app.services.ai.llm import LLMResponse
from app.services.ai.prompts import build_summary_prompt
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.ai.context import PromptContext
    from app.services.ai.llm import LLMProvider

__all__ = [
    "FALLBACK_MODEL",
    "MIN_SUMMARY_CHARS",
    "deterministic_pr_summary",
    "generate_pr_summary",
]

logger = get_logger(__name__)

#: Shortest response accepted as a summary. Anything below this is a refusal, a stray
#: "OK", or a truncated first token — all of which read worse than the template.
MIN_SUMMARY_CHARS: Final[int] = 60

#: ``LLMResponse.model``/``provider`` reported when the template produced the summary, so
#: ``pr_analyses.llm_model`` records honestly that no model was involved.
FALLBACK_MODEL: Final[str] = "deterministic"

#: Review-focus items rendered by the template. More than this and nobody reads the list.
_MAX_FOCUS_ITEMS: Final[int] = 5


def generate_pr_summary(
    provider: LLMProvider,
    context: PromptContext,
    pr_analysis: Any,
    signals: Any,
    *,
    max_tokens: int | None = None,
) -> tuple[str, LLMResponse]:
    """Produce the markdown summary of a pull request. Always succeeds.

    Args:
        provider: The LLM provider to call.
        context: The pull-request context from
            :meth:`~app.services.ai.context.ContextBuilder.build_pr_context`.
        pr_analysis: The ``pr_analyses`` row, read for its counters and risk score.
        signals: The :class:`AnalysisSignals` bundle — the source of every number in the
            fallback, and of the numbers the model is asked to quote.
        max_tokens: Output cap; ``None`` uses ``settings.llm_max_tokens``.

    Returns:
        ``(markdown, response)``. On the fallback path the response is synthetic:
        ``provider`` and ``model`` are :data:`FALLBACK_MODEL` and the token counts are
        zero, so cost accounting stays truthful.
    """
    try:
        response = provider.complete(build_summary_prompt(context), max_tokens=max_tokens)
    except Exception as exc:  # noqa: BLE001 - a summary is never allowed to fail
        logger.warning(
            "summary.provider_failed",
            provider=getattr(provider, "name", "llm"),
            error=redact_secrets(str(exc))[:200],
            fallback=FALLBACK_MODEL,
        )
        return _fallback(pr_analysis, signals, reason="provider_error")

    text = redact_secrets(str(response.text or "")).strip()
    if len(text) < MIN_SUMMARY_CHARS:
        logger.warning(
            "summary.too_short",
            provider=response.provider,
            model=response.model,
            characters=len(text),
            fallback=FALLBACK_MODEL,
        )
        return _fallback(pr_analysis, signals, reason="empty_response")

    logger.info(
        "summary.generated",
        provider=response.provider,
        model=response.model,
        characters=len(text),
        tokens_in=response.tokens_in,
        tokens_out=response.tokens_out,
    )
    return text, response


def _fallback(pr_analysis: Any, signals: Any, *, reason: str) -> tuple[str, LLMResponse]:
    """Build the deterministic summary and a synthetic response describing it."""
    markdown = deterministic_pr_summary(pr_analysis, signals)
    response = LLMResponse(
        text=markdown,
        model=FALLBACK_MODEL,
        tokens_in=0,
        tokens_out=0,
        cost_usd=0.0,
        provider=FALLBACK_MODEL,
        finish_reason=reason,
        raw={"fallback": True, "reason": reason},
    )
    return markdown, response


# ==================================================================== the template ===


def deterministic_pr_summary(pr_analysis: Any, signals: Any) -> str:
    """Render the pull-request summary from the signals alone, with no model involved.

    Follows the same ``## Summary`` / ``## Impact`` / ``## Review focus`` structure the
    prompt asks a model for, so the two paths are interchangeable downstream. Sections
    the evidence cannot support are omitted rather than padded — an empty "Impact"
    heading tells the reviewer nothing and costs a line of their attention.

    Args:
        pr_analysis: The ``pr_analyses`` row, used as a fallback source for counters.
        signals: The deterministic evidence bundle.

    Returns:
        GitHub-flavoured markdown, already secret-redacted.
    """
    files = _number(signals, "files_changed", _number(pr_analysis, "files_changed", 0))
    added = _number(signals, "lines_added", _number(pr_analysis, "additions", 0))
    removed = _number(signals, "lines_removed", _number(pr_analysis, "deletions", 0))
    symbols_changed = _number(
        signals, "symbols_changed", _number(pr_analysis, "symbols_changed", 0)
    )

    lines: list[str] = ["## Summary", ""]
    lines.append(_summary_sentence(files, added, removed, symbols_changed, signals))
    lines.append("")

    impact = _impact_bullets(pr_analysis, signals)
    if impact:
        lines.extend(["## Impact", "", *impact, ""])

    focus = _focus_items(signals)
    if focus:
        lines.extend(["## Review focus", ""])
        lines.extend(f"{index}. {item}" for index, item in enumerate(focus, start=1))
        lines.append("")

    return redact_secrets("\n".join(lines).rstrip() + "\n")


def _summary_sentence(
    files: int,
    added: int,
    removed: int,
    symbols_changed: int,
    signals: Any,
) -> str:
    """One sentence describing what the change is, quantified from the evidence."""
    parts = [
        f"{_plural(files, 'file')} changed (+{added}/-{removed})",
        f"{_plural(symbols_changed, 'symbol')} modified",
    ]
    breaking = [change for change in _sequence(signals, "signature_changes") if _breaking(change)]
    deleted = _sequence(signals, "deleted_public_symbols")

    sentence = ", ".join(parts) + "."
    if breaking:
        names = ", ".join(f"`{_name_of(change)}`" for change in breaking[:3])
        sentence += f" {_plural(len(breaking), 'public signature')} changed: {names}."
    elif deleted:
        names = ", ".join(f"`{name}`" for name in list(deleted)[:3])
        sentence += f" {_plural(len(deleted), 'public symbol')} removed: {names}."
    elif symbols_changed:
        sentence += " No public contract changed; this reads as an internal change."
    return sentence


def _impact_bullets(pr_analysis: Any, signals: Any) -> list[str]:
    """Quantified downstream reach, one bullet per non-zero signal."""
    direct = _number(signals, "direct_dependents", 0)
    indirect = _number(signals, "indirect_dependents", 0)
    apis = _number(signals, "apis_affected", _number(pr_analysis, "apis_affected", 0))
    tests = _number(signals, "tests_affected", _number(pr_analysis, "tests_affected", 0))
    blast = _number(signals, "blast_radius", _number(pr_analysis, "blast_radius", 0))
    cycles = _number(signals, "cycles_touched", 0)
    vulnerable = _number(signals, "vulnerable_dependencies", 0)
    security = _number(signals, "security_findings", 0)

    bullets: list[str] = []
    if direct or indirect:
        bullets.append(
            f"- {_plural(direct, 'direct dependent')} and "
            f"{_plural(indirect, 'indirect dependent')} in the dependency graph."
        )
    if apis:
        bullets.append(f"- {_plural(apis, 'API endpoint')} affected.")
    if tests:
        bullets.append(f"- {_plural(tests, 'test')} reach the changed code.")
    if blast:
        bullets.append(f"- Blast radius: {blast} symbols.")
    if cycles:
        bullets.append(f"- {_plural(cycles, 'dependency cycle')} touched.")
    if security or vulnerable:
        bullets.append(
            f"- {_plural(security, 'security finding')} and "
            f"{_plural(vulnerable, 'vulnerable dependency', 'vulnerable dependencies')}."
        )
    return bullets


def _focus_items(signals: Any) -> list[str]:
    """What a reviewer should actually check, most consequential first."""
    items: list[str] = []
    for change in _sequence(signals, "signature_changes"):
        if not _breaking(change):
            continue
        name = _name_of(change)
        location = _location_of(change)
        callers = _number(change, "caller_count", 0)
        suffix = f" — {_plural(callers, 'resolved caller')}" if callers else ""
        items.append(
            f"Verify every call site of `{name}` still matches the new signature{suffix}. "
            f"({location})"
        )
        if len(items) >= _MAX_FOCUS_ITEMS:
            return items

    for name in _sequence(signals, "deleted_public_symbols"):
        items.append(f"`{name}` was removed from the public surface; check nothing imports it.")
        if len(items) >= _MAX_FOCUS_ITEMS:
            return items

    for name in _sequence(signals, "missing_test_symbols"):
        items.append(f"No test in the index references `{name}`; a regression here is silent.")
        if len(items) >= _MAX_FOCUS_ITEMS:
            return items

    critical = _number(signals, "critical_security_findings", 0)
    if critical:
        items.append(
            f"{_plural(critical, 'critical security finding')} on changed lines — resolve "
            "before merging."
        )
    if not items:
        items.append("Nothing in the deterministic analysis stands out; a normal review applies.")
    return items[:_MAX_FOCUS_ITEMS]


# ========================================================================= helpers ===


def _breaking(change: Any) -> bool:
    """Whether a signature change was classified as breaking."""
    return bool(_value(change, ("is_breaking", "breaking")))


def _name_of(change: Any) -> str:
    """Qualified name of the symbol a signature change refers to."""
    return str(_value(change, ("qualified_name", "name")) or "(unknown symbol)")


def _location_of(change: Any) -> str:
    """``path:line`` of a signature change, degrading to the path or a placeholder."""
    path = str(_value(change, ("file_path", "path")) or "").strip().replace("\\", "/")
    line = _value(change, ("line", "start_line"))
    if path and line:
        return f"`{path.lstrip('/')}:{line}`"
    if path:
        return f"`{path.lstrip('/')}`"
    return "location not resolved"


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    """Render ``count`` with the right noun form."""
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _value(obj: Any, names: Sequence[str]) -> Any:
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


def _number(obj: Any, name: str, default: int = 0) -> int:
    """Read an integer-ish field, falling back to ``default``."""
    try:
        return int(_value(obj, (name,)) or default)
    except (TypeError, ValueError):
        return default


def _sequence(obj: Any, name: str) -> list[Any]:
    """Read a list-ish field as a list, tolerating scalars and ``None``."""
    value = _value(obj, (name,))
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]
