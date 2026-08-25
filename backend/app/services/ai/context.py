"""Assembling the prompt: which evidence gets sent, and which gets dropped.

Everything upstream of this module produces evidence; everything downstream consumes a
prompt. In between sits a hard constraint — a finite context window — and this module is
where that constraint is resolved. It is the most consequential file in the AI layer,
because what it drops the model cannot reason about, and what it keeps is what we pay for
on every pull request.

Priority, not proportion
------------------------
The naive approach is to give each section a share of the budget. That is exactly wrong:
a pull request with 300 changed files would then spend two thirds of the window listing
file names and have no room left for the four resolved callers that prove the breaking
change. Sections are therefore filled in strict priority order
(:data:`SECTION_PRIORITY`) — changed-symbol signatures, then the callers that were not
updated, then tool findings on changed lines, then test coverage, then retrieved
snippets, then churn — and a section that does not fit **whole** is dropped whole rather
than shown as a misleading partial list. Only sections in
:data:`TRUNCATABLE_SECTIONS`, whose records arrive already ranked, may be cut short.

The consequence is deliberate: on a huge diff the model receives complete evidence about
the most dangerous part of the change and is *told* that the rest was elided, instead of
receiving a uniformly thin slice of everything and quietly concluding that a symbol has
no callers when in fact its callers were the part that did not fit.

Snippets are truncated from the middle
--------------------------------------
:func:`truncate_middle` keeps the signature line and the head and tail of a snippet,
eliding the belly. A function's contract lives in its first line and its behaviour
usually in its last few; the twenty lines of argument validation in between are the part
a reviewer skims, so they are the part we drop.

Reporting what was lost
-----------------------
Whatever is dropped is recorded in ``evidence["context_truncated"]``. That entry is the
only reason a quality regression caused by a budget change is visible at all: without it,
"the model stopped finding breaking changes" and "we silently stopped sending it the
callers" look identical from the outside.

Every rendered line passes through
:func:`~codelens_analyzer.security.redaction.redact_secrets` on the way in, so a token
committed to the analysed repository can never reach a provider, a log line or the
persisted evidence.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from app.core.config import settings
from app.core.logging import get_logger
from app.schemas.assistant import Citation
from app.services.ai.prompts import (
    SYSTEM_CODE_ASSISTANT,
    SYSTEM_PR_REVIEWER,
    render_record,
)
from app.services.risk.rules import (
    CALLER_EDGE_TYPES,
    ImpactIndex,
    changed_lines,
    changed_paths,
    normalise_changed_symbols,
)
from codelens_analyzer.embeddings.chunking import estimate_tokens
from codelens_analyzer.security.redaction import redact_secrets

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.orm import Session

    from app.services.ai.retrieval import RetrievedChunk

__all__ = [
    "FIXED_PROMPT_TOKENS",
    "HEADING_TOKENS",
    "MAX_RECORDS_PER_SECTION",
    "MAX_SNIPPET_CHARS",
    "MIN_EVIDENCE_TOKENS",
    "MODEL_CONTEXT_TOKENS",
    "SECTION_PRIORITY",
    "TRUNCATABLE_SECTIONS",
    "ContextBuilder",
    "PromptContext",
    "context_window_tokens",
    "truncate_middle",
]

logger = get_logger(__name__)

#: Section fill order. The first entries are scaffolding — a handful of tokens each, and
#: every other section is uninterpretable without them. The rest is the normative
#: priority: signatures, then un-updated callers, then tool findings on changed lines,
#: then coverage, then retrieved code, then churn.
SECTION_PRIORITY: Final[tuple[str, ...]] = (
    "change_summary",
    "changed_files",
    "changed_symbols",
    "callers",
    "tool_findings",
    "vulnerable_dependencies",
    "untested",
    "tests",
    "endpoints",
    "cycles",
    "retrieved",
    "churn",
)

#: Sections whose records arrive already ranked, so showing the first N is honest. Every
#: other section is all-or-nothing: half a file list reads as a complete file list.
TRUNCATABLE_SECTIONS: Final[frozenset[str]] = frozenset(
    {"callers", "changed_symbols", "churn", "retrieved", "tests", "tool_findings", "untested"}
)

#: Approximate cost of one ``### HEADING (n)`` line plus its blank separator.
HEADING_TOKENS: Final[int] = 8

#: Records rendered per section. Matches ``prompts.DEFAULT_MAX_RECORDS`` so that the
#: budget arithmetic here and the elision in ``render_evidence_block`` agree.
MAX_RECORDS_PER_SECTION: Final[int] = 40

#: Conservative context window assumed for a hosted model. Every provider CodeLens
#: supports offers at least this much, so the budget is safe without a per-model table
#: that would go stale on every vendor release.
MODEL_CONTEXT_TOKENS: Final[int] = 16_384

#: Tokens reserved for the parts of the prompt this module does not control: the system
#: prompt, the few-shot examples and the task instruction. Measured against the current
#: ``prompts.py`` with headroom, because under-reserving truncates the model's answer.
FIXED_PROMPT_TOKENS: Final[int] = 1_800

#: Floor on the evidence budget. Below this a prompt is not worth sending, so a
#: mis-configured tiny window degrades to "a little evidence" rather than "none".
MIN_EVIDENCE_TOKENS: Final[int] = 512

#: Characters kept from one retrieved snippet before the middle is elided.
MAX_SNIPPET_CHARS: Final[int] = 900

#: Marker left where a snippet's middle was removed.
_ELISION_MARKER: Final[str] = "… [{count} line(s) elided] …"

#: Caller edge kinds rendered in the ``callers`` section. Re-exported from the rules so
#: the prompt and the deterministic findings agree on what "a caller" means.
_CALLER_EDGE_VALUES: Final[frozenset[str]] = CALLER_EDGE_TYPES


# ================================================================== the context object ===


@dataclass(slots=True)
class PromptContext:
    """Everything a prompt builder in :mod:`app.services.ai.prompts` needs.

    Attributes:
        system: System prompt for this task. Overrides the prompt module's default.
        sections: Ordered ``(title, body)`` narrative blocks, rendered after the evidence
            block. Used for prose the record grammar cannot express — code snippets,
            mainly.
        evidence: Section key -> pre-rendered record lines. Keys are the canonical ones
            in ``prompts.EVIDENCE_SECTION_ORDER``. Keys beginning with ``_`` are
            machine-readable side channels and are never rendered into the prompt.
        citations: Exact ``file:line-range`` references for everything shown, derived
            from what was retrieved — never from what the model claims it used.
        token_estimate: Estimated size of the assembled prompt, including the fixed
            overhead in :data:`FIXED_PROMPT_TOKENS`.
    """

    system: str = ""
    sections: list[tuple[str, str]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)
    citations: list[Citation] = field(default_factory=list)
    token_estimate: int = 0

    @property
    def scope(self) -> Mapping[str, Any]:
        """The machine-readable validation scope (changed files and their line ranges).

        Written under the private ``_scope`` key so that
        :func:`~app.services.ai.prompts.render_evidence_block` never renders it, while
        :func:`~app.services.ai.findings.generate_findings` can validate against it.
        """
        value = self.evidence.get("_scope")
        return value if isinstance(value, Mapping) else {}

    @property
    def truncation(self) -> Mapping[str, Any]:
        """What the token budget forced out of this prompt, if anything."""
        value = self.evidence.get("context_truncated")
        return value if isinstance(value, Mapping) else {}


# ========================================================================= text utils ===


def truncate_middle(
    text: str,
    *,
    max_chars: int = MAX_SNIPPET_CHARS,
    keep_head_lines: int = 1,
) -> str:
    """Shorten ``text`` from the middle, always keeping its first line.

    A code snippet's first line is its signature — the one line that must survive, since
    it is what the model reasons about and what the citation points at. The head and tail
    are then filled alternately from the remaining lines until the budget is spent, and
    the gap is marked so the model knows something is missing rather than assuming the
    function ends where the snippet does.

    Args:
        text: The snippet.
        max_chars: Character budget for the result, including the elision marker.
        keep_head_lines: Leading lines that are never dropped (the signature, plus a
            decorator or two when the caller asks for more).

    Returns:
        ``text`` unchanged when it already fits, else the truncated form.
    """
    body = str(text or "")
    if len(body) <= max_chars:
        return body

    lines = body.splitlines()
    head = lines[: max(0, keep_head_lines)]
    rest = lines[max(0, keep_head_lines) :]
    if not rest:
        return body[:max_chars]

    used = sum(len(line) + 1 for line in head)
    marker = _ELISION_MARKER.format(count=len(rest))
    budget = max_chars - used - len(marker) - 1
    if budget <= 0:
        return "\n".join([*head, marker])

    front: list[str] = []
    back: list[str] = []
    low, high = 0, len(rest) - 1
    take_front = True
    while low <= high:
        index = low if take_front else high
        cost = len(rest[index]) + 1
        if budget - cost < 0:
            break
        budget -= cost
        if take_front:
            front.append(rest[index])
            low += 1
        else:
            back.append(rest[index])
            high -= 1
        take_front = not take_front

    dropped = len(rest) - len(front) - len(back)
    if dropped <= 0:
        return "\n".join([*head, *front, *reversed(back)])
    return "\n".join([*head, *front, _ELISION_MARKER.format(count=dropped), *reversed(back)])


def context_window_tokens() -> int:
    """Tokens the configured model accepts in one request.

    Ollama's window is set explicitly by the operator (``OLLAMA_NUM_CTX``) and is usually
    far smaller than a hosted model's, so it is read from settings; everything else uses
    the conservative :data:`MODEL_CONTEXT_TOKENS` floor rather than a per-model table that
    would be wrong within a release.

    Returns:
        The window size in tokens.
    """
    if str(settings.llm_provider or "").strip().lower() == "ollama":
        return max(MIN_EVIDENCE_TOKENS * 2, int(settings.ollama_num_ctx))
    return MODEL_CONTEXT_TOKENS


# ======================================================================== the builder ===


@dataclass(slots=True)
class _Section:
    """One candidate evidence section, priced before the budget is applied.

    Attributes:
        key: Canonical section key from ``prompts.EVIDENCE_SECTION_ORDER``.
        lines: Rendered records, ranked most important first, capped by
            :meth:`price`.
        costs: Token cost of each surviving record.
        available: How many records existed before the per-section cap — the
            denominator the truncation report needs, so "40 files" is never presented
            as though it were all of them.
    """

    key: str
    lines: list[str]
    costs: list[int] = field(default_factory=list)
    available: int = 0

    def price(self, limit: int) -> _Section:
        """Cap the records at ``limit`` and estimate each one's token cost.

        Returns:
            ``self``, so the call chains at the construction site.
        """
        self.available = len(self.lines)
        if self.available > limit:
            self.lines = self.lines[:limit]
        self.costs = [estimate_tokens(line) + 1 for line in self.lines]
        return self

    @property
    def whole(self) -> int:
        """Tokens needed to include every surviving record plus the heading."""
        return HEADING_TOKENS + sum(self.costs)


class ContextBuilder:
    """Builds token-budgeted prompt contexts for pull-request review and for Q&A.

    Deliberately pure: the builder issues no query and holds no session, which is what
    makes prompt construction testable without a database and reproducible byte for byte
    across runs. ``db`` is accepted by :meth:`build_pr_context` so that every service in
    ``app/services`` has the same call shape, not because it is used.

    Attributes:
        window_tokens: The model's context window.
        reserved_output_tokens: Tokens held back for the completion.
        max_records_per_section: Records considered per section before the budget runs.
    """

    def __init__(
        self,
        *,
        window_tokens: int | None = None,
        reserved_output_tokens: int | None = None,
        max_records_per_section: int = MAX_RECORDS_PER_SECTION,
    ) -> None:
        """Configure the budget.

        Args:
            window_tokens: Model context window; ``None`` uses
                :func:`context_window_tokens`.
            reserved_output_tokens: Tokens held back for the model's answer; ``None``
                uses ``settings.llm_max_tokens``.
            max_records_per_section: Upper bound on records per section, before the
                budget is applied.
        """
        self.window_tokens = int(window_tokens or context_window_tokens())
        reserved = (
            reserved_output_tokens
            if reserved_output_tokens is not None
            else settings.llm_max_tokens
        )
        self.reserved_output_tokens = int(reserved)
        self.max_records_per_section = max(1, int(max_records_per_section))

    @property
    def evidence_budget(self) -> int:
        """Tokens available for evidence, after output and fixed-prompt reservations."""
        available = self.window_tokens - self.reserved_output_tokens - FIXED_PROMPT_TOKENS
        return max(MIN_EVIDENCE_TOKENS, available)

    # -------------------------------------------------------------- pull requests ---

    def build_pr_context(
        self,
        db: Session | None,
        pr_analysis: Any,
        signals: Any,
        impact: Any = None,
        diff: Any = None,
        tool_findings: Sequence[Any] = (),
        retrieved: Sequence[RetrievedChunk] = (),
    ) -> PromptContext:
        """Assemble the evidence bundle for a pull-request review.

        Args:
            db: Accepted for call-shape symmetry with the rest of ``app/services``; this
                builder is pure and issues no query.
            pr_analysis: The ``pr_analyses`` row (or any object with its counters).
            signals: The :class:`AnalysisSignals` bundle — the only source of the risk
                numbers.
            impact: Impact analysis or dependency graph, in any shape
                :class:`~app.services.risk.rules.ImpactIndex` accepts.
            diff: The pull request diff, in any shape
                :func:`~app.services.risk.rules.changed_paths` accepts.
            tool_findings: Normalised static-analysis findings, already scoped to the
                diff by ``services/analysis/static_analysis``.
            retrieved: Chunks from :class:`~app.services.ai.retrieval.HybridRetriever`.

        Returns:
            A :class:`PromptContext` whose ``evidence`` is ready for
            :func:`~app.services.ai.prompts.build_findings_prompt`.
        """
        index = ImpactIndex.from_impact(impact)
        touched = changed_paths(diff)
        line_ranges = _changed_lines_of(diff)
        symbols = normalise_changed_symbols(signals) or normalise_changed_symbols(diff)
        untested = {str(name) for name in _sequence(signals, "missing_test_symbols")}
        raw_symbols = _raw_changed_symbols(signals, diff)
        public_names = _public_symbol_names(signals, diff)

        ranked_chunks = self._ordered_retrieved(retrieved, touched)

        def priced(key: str, lines: list[str]) -> _Section:
            """Cap and price one candidate section."""
            return _Section(key, lines).price(self.max_records_per_section)

        candidates = [
            priced("change_summary", self._change_summary(pr_analysis, signals)),
            priced("changed_files", self._changed_files(diff, touched)),
            priced(
                "changed_symbols",
                self._changed_symbols(symbols, signals, index, untested, public_names, raw_symbols),
            ),
            priced("callers", self._callers(symbols, signals, index, touched)),
            priced("tool_findings", self._tool_findings(tool_findings)),
            priced("vulnerable_dependencies", self._vulnerable_dependencies(tool_findings)),
            priced("untested", self._untested(untested, symbols, index)),
            priced("tests", self._tests(signals)),
            priced("endpoints", self._endpoints(signals, index)),
            priced("cycles", self._cycles(index, touched)),
            priced("retrieved", [_retrieved_record(chunk) for chunk in ranked_chunks]),
            priced("churn", self._churn(signals)),
        ]
        ordered = sorted(candidates, key=lambda section: SECTION_PRIORITY.index(section.key))

        evidence, truncation, used = self._fit(ordered)
        evidence["_scope"] = {
            "changed_files": sorted(touched),
            "changed_lines": {path: sorted(lines) for path, lines in line_ranges.items()},
        }
        if truncation:
            evidence["context_truncated"] = truncation

        kept_chunks = ranked_chunks[: len(evidence.get("retrieved", ()))]
        sections, cited, snippet_tokens = self._code_sections(
            kept_chunks,
            self.evidence_budget - used,
        )
        context = PromptContext(
            system=SYSTEM_PR_REVIEWER,
            sections=sections,
            evidence=evidence,
            citations=_citations_for(cited or kept_chunks, limit=len(retrieved)),
            token_estimate=used + snippet_tokens + FIXED_PROMPT_TOKENS,
        )
        logger.info(
            "context.pr_built",
            sections=[key for key in evidence if not key.startswith("_")],
            records=sum(len(v) for k, v in evidence.items() if isinstance(v, list)),
            code_snippets=len(cited),
            budget_tokens=self.evidence_budget,
            token_estimate=context.token_estimate,
            dropped=list(truncation.get("dropped_sections", ())) if truncation else [],
        )
        return context

    # ------------------------------------------------------------------------ q&a ---

    def build_qa_context(
        self,
        question: str,
        retrieved: Sequence[RetrievedChunk] = (),
        history: Sequence[Any] = (),
    ) -> PromptContext:
        """Assemble the retrieved-code context for one assistant question.

        Unlike the review context this one is mostly *code*, not records: the assistant
        has to quote real source and cite exact line ranges, so each chunk is rendered as
        a fenced block labelled with its ``path:start-end``. Snippets are truncated from
        the middle so that a 400-line class still contributes its signature and its
        shape.

        Args:
            question: The user's question, verbatim. Counted against the budget.
            retrieved: Chunks from :class:`~app.services.ai.retrieval.HybridRetriever`,
                best first.
            history: Prior conversation turns, replayed by
                :func:`~app.services.ai.prompts.build_qa_prompt` and therefore charged to
                the same budget.

        Returns:
            A :class:`PromptContext` whose ``sections`` carry the code and whose
            ``citations`` are exact.
        """
        budget = self.evidence_budget - estimate_tokens(str(question or ""))
        budget -= sum(estimate_tokens(_history_text(turn)) for turn in history)
        budget = max(MIN_EVIDENCE_TOKENS // 2, budget)

        blocks: list[str] = []
        records: list[str] = []
        kept: list[RetrievedChunk] = []
        used = 0
        for chunk in retrieved:
            block = _fenced_block(chunk)
            cost = estimate_tokens(block)
            if used + cost > budget and kept:
                break
            blocks.append(block)
            records.append(_retrieved_record(chunk))
            kept.append(chunk)
            used += cost

        sections: list[tuple[str, str]] = []
        if blocks:
            sections.append(("retrieved source", redact_secrets("\n\n".join(blocks))))
        else:
            sections.append(
                (
                    "retrieved source",
                    "(nothing in the index matched this question)",
                )
            )

        evidence: dict[str, Any] = {"retrieved": records}
        if len(kept) < len(retrieved):
            evidence["context_truncated"] = {
                "dropped_sections": [],
                "truncated_sections": [f"retrieved:{len(kept)}/{len(retrieved)}"],
                "budget_tokens": budget,
                "used_tokens": used,
            }

        context = PromptContext(
            system=SYSTEM_CODE_ASSISTANT,
            sections=sections,
            evidence=evidence,
            citations=_citations_for(kept, limit=len(kept)),
            token_estimate=used + estimate_tokens(str(question or "")) + FIXED_PROMPT_TOKENS,
        )
        logger.debug(
            "context.qa_built",
            retrieved=len(retrieved),
            included=len(kept),
            budget_tokens=budget,
            token_estimate=context.token_estimate,
        )
        return context

    # -------------------------------------------------------------------- budgeting ---

    def _fit(self, sections: Sequence[_Section]) -> tuple[dict[str, Any], dict[str, Any], int]:
        """Fill sections in priority order until the budget is spent.

        A section that does not fit whole is dropped whole, unless it is in
        :data:`TRUNCATABLE_SECTIONS`, in which case its already-ranked head is kept. The
        loop continues past a dropped section on purpose: a cheap low-priority section
        that still fits is worth more to the model than the empty space left behind by an
        expensive one.

        Args:
            sections: Priced sections, already in priority order.

        Returns:
            ``(evidence, truncation, used_tokens)``. ``truncation`` is empty when
            everything fitted.
        """
        budget = self.evidence_budget
        remaining = budget
        evidence: dict[str, Any] = {}
        dropped: list[str] = []
        shortened: list[str] = []

        for section in sections:
            if not section.lines:
                continue
            if section.whole <= remaining:
                evidence[section.key] = section.lines
                remaining -= section.whole
                if section.available > len(section.lines):
                    shortened.append(f"{section.key}:{len(section.lines)}/{section.available}")
                continue
            if section.key not in TRUNCATABLE_SECTIONS:
                dropped.append(section.key)
                continue

            used = HEADING_TOKENS
            kept: list[str] = []
            for line, cost in zip(section.lines, section.costs, strict=True):
                if used + cost > remaining:
                    break
                kept.append(line)
                used += cost
            if kept:
                evidence[section.key] = kept
                shortened.append(f"{section.key}:{len(kept)}/{section.available}")
                remaining -= used
            else:
                dropped.append(section.key)

        truncation: dict[str, Any] = {}
        if dropped or shortened:
            truncation = {
                "dropped_sections": dropped,
                "truncated_sections": shortened,
                "budget_tokens": budget,
                "used_tokens": budget - remaining,
            }
            logger.warning(
                "context.truncated",
                dropped_sections=dropped,
                truncated_sections=shortened,
                budget_tokens=budget,
            )
        return evidence, truncation, budget - remaining

    # ------------------------------------------------------------------- sections ---

    def _change_summary(self, pr_analysis: Any, signals: Any) -> list[str]:
        """One record stating the size and reach of the change."""
        added = _number(signals, "lines_added", _number(pr_analysis, "additions", 0))
        removed = _number(signals, "lines_removed", _number(pr_analysis, "deletions", 0))
        fields = {
            "files": _number(signals, "files_changed", _number(pr_analysis, "files_changed", 0)),
            "lines": f"+{added}/-{removed}",
            "symbols_changed": _number(signals, "symbols_changed", 0),
            "symbols_affected": _number(signals, "symbols_affected", 0),
            "dependents": _number(signals, "direct_dependents", 0),
            "dependencies": _number(signals, "indirect_dependents", 0),
            "apis": _number(signals, "apis_affected", 0),
            "tests": _number(signals, "tests_affected", 0),
            "blast_radius": _number(signals, "blast_radius", 0),
            "risk": _value(pr_analysis, ("risk_score",)),
        }
        return [_line(render_record(name="pull-request", fields=fields))]

    def _changed_files(self, diff: Any, touched: set[str]) -> list[str]:
        """One record per file the diff touches."""
        rendered: list[tuple[str, str]] = []
        seen: set[str] = set()
        for entry in _diff_files(diff):
            if isinstance(entry, str):
                path = _normalise(entry)
                if path and path not in seen:
                    seen.add(path)
                    rendered.append((path, _line(render_record(file_path=path))))
                continue
            path = _normalise(_value(entry, ("path", "new_path", "filename")) or "")
            if not path or path in seen:
                continue
            seen.add(path)
            fields = {
                "change": _value(entry, ("change_type", "status")),
                "lines": f"+{_number(entry, 'additions', 0)}/-{_number(entry, 'deletions', 0)}",
            }
            rendered.append((path, _line(render_record(file_path=path, fields=fields))))

        for path in sorted(touched - seen):
            rendered.append((path, _line(render_record(file_path=path))))
        rendered.sort(key=lambda item: item[0])
        return [line for _, line in rendered]

    def _changed_symbols(
        self,
        symbols: Sequence[Any],
        signals: Any,
        index: ImpactIndex,
        untested: set[str],
        public_names: set[str],
        raw: Mapping[str, Any],
    ) -> list[str]:
        """One record per changed symbol, carrying its signature change when there is one.

        Ordered most dangerous first — signature changes, then dependent count — because
        this is a truncatable section and the head is what survives a tight budget.
        """
        changes = {
            str(_value(change, ("qualified_name", "name")) or ""): change
            for change in _iter(signals, ("signature_changes",))
        }
        rows: list[tuple[tuple[int, int], str]] = []
        for symbol in symbols[: self.max_records_per_section * 2]:
            name = symbol.qualified_name
            node = index.find(name, symbol.file_path or None)
            dependents = len(index.dependents(node.id, _CALLER_EDGE_VALUES)) if node else 0
            change = changes.get(name)
            extra: list[str] = []
            if change is not None:
                extra.append(f"old: {_signature(change, 'old_signature')}")
                extra.append(f"new: {_signature(change, 'new_signature')}")
            fields = {
                "change": symbol.change_type
                or _value(raw.get(name), ("change_kind", "change_type", "status")),
                "signature_changed": change is not None,
                "public": name in public_names,
                "tested": name not in untested,
                "dependents": dependents,
                "complexity": symbol.complexity or None,
                "complexity_delta": symbol.complexity_delta or None,
            }
            rendered = render_record(
                file_path=symbol.file_path or (node.file_path if node else ""),
                line=symbol.line or (node.line if node else None),
                name=name,
                symbol_type=symbol.symbol_type,
                fields=fields,
                extra_lines=extra,
            )
            rank = (0 if change is not None else 1, -dependents)
            rows.append((rank, _line(rendered)))
        rows.sort(key=lambda item: item[0])
        return [line for _, line in rows]

    def _callers(
        self,
        symbols: Sequence[Any],
        signals: Any,
        index: ImpactIndex,
        touched: set[str],
    ) -> list[str]:
        """Resolved callers of the changed symbols, un-updated ones first.

        ``updated_in_pr=no`` is the single highest-value fact in the whole bundle: it is
        what turns "the signature changed" into "and this call site still passes the old
        arguments". Those records are therefore emitted first, so a truncated section
        keeps them.
        """
        wanted: list[tuple[str, str | None]] = [
            (symbol.qualified_name, symbol.file_path or None) for symbol in symbols
        ]
        for change in _iter(signals, ("signature_changes",)):
            name = str(_value(change, ("qualified_name", "name")) or "")
            if name:
                declared = _normalise(_value(change, ("file_path", "path")) or "")
                wanted.append((name, declared or None))

        rows: list[tuple[tuple[int, str], str]] = []
        seen: set[str] = set()
        for name, declared_in in wanted:
            node = index.find(name, declared_in)
            if node is None:
                continue
            for caller, edge in index.dependents(node.id, _CALLER_EDGE_VALUES):
                key = f"{caller.id}->{node.id}"
                if key in seen:
                    continue
                seen.add(key)
                updated = caller.file_path in touched
                rendered = render_record(
                    file_path=caller.file_path,
                    line=caller.line or edge.line,
                    name=caller.qualified_name,
                    symbol_type=caller.symbol_type,
                    fields={
                        "calls": node.qualified_name,
                        "kind": edge.type,
                        "depth": 1,
                        "updated_in_pr": updated,
                        "confidence": round(float(edge.confidence or 1.0), 2),
                    },
                )
                rows.append(((1 if updated else 0, caller.id), _line(rendered)))
        rows.sort(key=lambda item: item[0])
        return [line for _, line in rows]

    def _tool_findings(self, tool_findings: Sequence[Any]) -> list[str]:
        """Static-analysis findings, most severe first."""
        rows: list[tuple[int, str]] = []
        for finding in tool_findings or ():
            category = str(_value(finding, ("category",)) or "")
            if category == "vulnerable_dependency":
                continue
            severity = str(_value(finding, ("severity",)) or "medium").lower()
            rendered = render_record(
                file_path=_normalise(_value(finding, ("path", "file_path", "file")) or ""),
                line=_int_or_none(_value(finding, ("line",))),
                name=str(_value(finding, ("rule_id", "rule", "code")) or ""),
                fields={
                    "tool": _value(finding, ("tool",)),
                    "severity": severity,
                    "category": category or None,
                },
                text=str(_value(finding, ("message", "text")) or ""),
            )
            rows.append((-_SEVERITY_RANK.get(severity, 2), _line(rendered)))
        rows.sort(key=lambda item: item[0])
        return [line for _, line in rows]

    def _vulnerable_dependencies(self, tool_findings: Sequence[Any]) -> list[str]:
        """Advisory findings from the lockfile auditors, kept out of the noise budget."""
        rows: list[str] = []
        for finding in tool_findings or ():
            if str(_value(finding, ("category",)) or "") != "vulnerable_dependency":
                continue
            rendered = render_record(
                file_path=_normalise(_value(finding, ("path", "file_path")) or ""),
                line=_int_or_none(_value(finding, ("line",))),
                name=str(_value(finding, ("rule_id", "rule")) or "advisory"),
                fields={
                    "tool": _value(finding, ("tool",)),
                    "severity": str(_value(finding, ("severity",)) or "high").lower(),
                },
                text=str(_value(finding, ("message", "text")) or ""),
            )
            rows.append(_line(rendered))
        return rows

    def _untested(
        self,
        untested: set[str],
        symbols: Sequence[Any],
        index: ImpactIndex,
    ) -> list[str]:
        """Changed symbols with no covering test, located as precisely as possible."""
        locations = {symbol.qualified_name: (symbol.file_path, symbol.line) for symbol in symbols}
        rows: list[str] = []
        for name in sorted(untested):
            file_path, line = locations.get(name, ("", None))
            node = index.find(name, file_path or None)
            if node is not None:
                file_path = file_path or node.file_path
                line = line or node.line
            dependents = len(index.dependents(node.id, _CALLER_EDGE_VALUES)) if node else 0
            rows.append(
                _line(
                    render_record(
                        file_path=file_path,
                        line=line,
                        name=name,
                        symbol_type=node.symbol_type if node else "",
                        fields={"tested": False, "dependents": dependents},
                    )
                )
            )
        return rows

    def _tests(self, signals: Any) -> list[str]:
        """Existing tests that reach the changed code, when the analyser reported them."""
        rows: list[str] = []
        for entry in _iter(signals, ("covering_tests", "tests", "test_links")):
            if isinstance(entry, str):
                rows.append(_line(render_record(name=entry, fields={"kind": "test"})))
                continue
            name = str(_value(entry, ("qualified_name", "test_qualified_name", "name")) or "")
            if not name:
                continue
            rows.append(
                _line(
                    render_record(
                        file_path=_normalise(
                            _value(entry, ("file_path", "test_file", "path")) or ""
                        ),
                        line=_int_or_none(_value(entry, ("line", "start_line"))),
                        name=name,
                        fields={
                            "tests": _value(entry, ("target_qualified_name", "target", "covers")),
                            "confidence": _value(entry, ("confidence",)),
                        },
                    )
                )
            )
        return rows

    def _endpoints(self, signals: Any, index: ImpactIndex) -> list[str]:
        """HTTP endpoints the change reaches — risk that escapes the repository."""
        rows: list[str] = []
        for entry in _iter(signals, ("affected_endpoints", "endpoints", "apis")):
            if isinstance(entry, str):
                rows.append(_line(render_record(name=entry, fields={"kind": "endpoint"})))
                continue
            handler = str(_value(entry, ("handler_qualified_name", "handler", "name")) or "")
            node = index.find(handler) if handler else None
            method = str(_value(entry, ("method",)) or "").upper()
            route = str(_value(entry, ("path", "route")) or "")
            rows.append(
                _line(
                    render_record(
                        file_path=node.file_path if node else "",
                        line=node.line if node else _int_or_none(_value(entry, ("line",))),
                        name=handler or route,
                        symbol_type="api_endpoint",
                        fields={"kind": "endpoint"},
                        text=f"{method} {route}".strip(),
                    )
                )
            )
        return rows

    def _cycles(self, index: ImpactIndex, touched: set[str]) -> list[str]:
        """Dependency cycles that pass through a file this pull request changed."""
        rows: list[str] = []
        for cycle in index.cycles:
            files = {index.nodes[node].file_path for node in cycle if node in index.nodes}
            if touched and not (files & touched):
                continue
            names = [
                index.nodes[node].qualified_name if node in index.nodes else node for node in cycle
            ]
            rows.append(
                _line(
                    render_record(
                        file_path=sorted(files)[0] if files else "",
                        name=f"cycle-of-{len(cycle)}",
                        fields={"kind": "cycle"},
                        text=" -> ".join(names[:8]),
                    )
                )
            )
        return rows

    def _churn(self, signals: Any) -> list[str]:
        """File churn and hotspot scores. Lowest priority: context, not evidence."""
        rows: list[str] = []
        for entry in _iter(signals, ("hotspots", "churn", "file_churn")):
            if isinstance(entry, str):
                rows.append(_line(render_record(file_path=_normalise(entry))))
                continue
            path = _normalise(_value(entry, ("path", "file_path", "file")) or "")
            if not path:
                continue
            rows.append(
                _line(
                    render_record(
                        file_path=path,
                        fields={
                            "commits": _value(entry, ("commit_count", "commits")),
                            "authors": _value(entry, ("author_count", "authors")),
                            "churn": _value(entry, ("churn_90d", "churn_30d", "churn")),
                            "hotspot": _value(entry, ("hotspot_score", "hotspot", "score")),
                        },
                    )
                )
            )
        if not rows:
            churn = _number(signals, "churn_score", 0)
            hotspot = _number(signals, "hotspot_score", 0)
            if churn or hotspot:
                rows.append(
                    _line(
                        render_record(
                            name="repository",
                            fields={"churn": churn, "hotspot": hotspot},
                        )
                    )
                )
        return rows

    @staticmethod
    def _ordered_retrieved(
        retrieved: Sequence[RetrievedChunk],
        touched: set[str],
    ) -> list[RetrievedChunk]:
        """Rank retrieved chunks for the review context.

        Chunks in files the diff already covers are ranked last: those symbols are shown
        in full in ``changed_symbols``, so a retrieved copy of the same code buys nothing
        and costs the budget that a near-duplicate elsewhere in the repository needs.
        """
        return sorted(retrieved, key=lambda chunk: 1 if chunk.file_path in touched else 0)

    def _code_sections(
        self,
        chunks: Sequence[RetrievedChunk],
        budget: int,
    ) -> tuple[list[tuple[str, str]], list[RetrievedChunk], int]:
        """Render surviving chunks as fenced code, within whatever budget is left.

        Snippets go in a narrative section rather than in the evidence block because the
        record grammar strips the indentation off continuation lines — harmless for a
        signature, fatal for Python. The evidence block keeps the compact, parseable
        record; the code itself is shown here, fenced and labelled with its exact
        ``path:start-end``.

        Args:
            chunks: The chunks whose records survived the evidence budget.
            budget: Tokens still unspent.

        Returns:
            ``(sections, included, tokens_used)``.
        """
        if not chunks or budget <= 0:
            return [], [], 0
        blocks: list[str] = []
        included: list[RetrievedChunk] = []
        used = HEADING_TOKENS
        for chunk in chunks:
            block = _fenced_block(chunk)
            cost = estimate_tokens(block)
            if used + cost > budget:
                break
            blocks.append(block)
            included.append(chunk)
            used += cost
        if not blocks:
            return [], [], 0
        joined = "\n\n".join(blocks)
        return [("retrieved source", redact_secrets(joined))], included, used


# =========================================================================== helpers ===

#: Severity ordering used when ranking tool findings for the prompt.
_SEVERITY_RANK: Final[Mapping[str, int]] = {
    "info": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}


def _line(rendered: str) -> str:
    """Redact a rendered record and strip the bullet the prompt renderer re-adds."""
    text = redact_secrets(rendered).strip()
    return text[2:].strip() if text.startswith("- ") else text


def _fenced_block(chunk: RetrievedChunk) -> str:
    """Render one retrieved chunk as a labelled, fenced code block for the Q&A prompt."""
    snippet = truncate_middle(chunk.text, max_chars=MAX_SNIPPET_CHARS)
    language = chunk.language if chunk.language and chunk.language != "unknown" else ""
    header = f"{chunk.citation}"
    if chunk.qualified_name:
        header = f"{header} — {chunk.qualified_name}"
    return f"{header}\n```{language}\n{snippet}\n```"


def _retrieved_record(chunk: RetrievedChunk) -> str:
    """Render one retrieved chunk as a compact evidence record.

    The code itself is *not* inlined here. ``render_record`` strips leading whitespace
    from continuation lines, which is harmless for a signature and destroys a Python
    snippet's meaning, so the source is rendered as a fenced narrative section instead
    (see :meth:`ContextBuilder._code_sections`) and this record carries the identity, the
    exact line range and the declaration line.
    """
    return _line(
        render_record(
            file_path=chunk.file_path,
            line=chunk.start_line or None,
            name=chunk.qualified_name or chunk.file_path,
            symbol_type=chunk.symbol_type,
            fields={
                "lines": f"{chunk.start_line}-{chunk.end_line}",
                "score": round(float(chunk.score), 4),
                "kind": ",".join(chunk.strategies) or None,
            },
            extra_lines=[chunk.signature] if chunk.signature else None,
        )
    )


def _citations_for(chunks: Sequence[RetrievedChunk], *, limit: int) -> list[Citation]:
    """Build citations from what was actually retrieved.

    Citations are never parsed out of model output: a model that invents a path would
    then have invented a citation, which is the one failure this product cannot ship.
    """
    citations: list[Citation] = []
    for chunk in list(chunks)[: max(0, limit)]:
        citations.append(
            Citation(
                file_path=chunk.file_path,
                start_line=chunk.start_line or None,
                end_line=chunk.end_line or None,
                symbol=chunk.qualified_name or None,
                snippet=redact_secrets(truncate_middle(chunk.text, max_chars=280)),
                score=float(chunk.score),
            )
        )
    return citations


def _history_text(turn: Any) -> str:
    """Extract the text of one replayed conversation turn, whatever shape it is."""
    if isinstance(turn, Mapping):
        return str(turn.get("content") or "")
    return str(getattr(turn, "content", "") or "")


def _changed_lines_of(diff: Any) -> dict[str, set[int]]:
    """Read ``path -> added line numbers`` from whatever diff shape arrived.

    ``DiffAnalysis`` exposes the mapping directly and keeps the per-file line sets one
    level down on ``.diff``; :func:`app.services.risk.rules.changed_lines` only knows how
    to walk the latter. Preferring the explicit attribute keeps the line-scope check
    working for the orchestrator's own type, which is the one that matters.
    """
    explicit = _value(diff, ("changed_lines",))
    if isinstance(explicit, Mapping) and explicit:
        return {
            _normalise(path): {int(line) for line in lines}
            for path, lines in explicit.items()
            if str(path).strip()
        }
    direct = changed_lines(diff)
    if direct:
        return direct
    inner = _value(diff, ("diff",))
    return changed_lines(inner) if inner is not None else {}


def _diff_files(diff: Any) -> list[Any]:
    """Return the per-file diff entries, preferring the richest shape available.

    ``DiffResult.files`` carries change type and line counts; ``DiffAnalysis`` keeps that
    one level down and offers only a list of paths at the top. Both are accepted, and the
    detailed one wins so the ``changed_files`` records keep their ``+n/-m``.
    """
    entries = _iter(diff, ("files", "file_diffs"))
    if entries:
        return entries
    inner = _value(diff, ("diff",))
    if inner is not None:
        entries = _iter(inner, ("files", "file_diffs"))
        if entries:
            return entries
    return _iter(diff, ("changed_files",))


def _raw_changed_symbols(signals: Any, diff: Any) -> dict[str, Any]:
    """Index the *raw* changed-symbol entries by qualified name.

    :func:`~app.services.risk.rules.normalise_changed_symbols` deliberately narrows each
    entry to the fields the rules need, which drops two the prompt wants:
    ``change_kind`` (the analyzer's name for ``change_type``) and ``is_exported``. Rather
    than widen the shared normaliser, this reads them back off the originals.
    """
    index: dict[str, Any] = {}
    for source in (signals, diff):
        for entry in _iter(source, ("changed_symbols", "symbols", "changed")):
            if isinstance(entry, str):
                continue
            name = str(_value(entry, ("qualified_name", "qname", "name")) or "")
            if name:
                index.setdefault(name, entry)
    return index


def _public_symbol_names(signals: Any, diff: Any) -> set[str]:
    """Collect the qualified names the evidence shows are part of the public surface.

    ``public=yes`` is what lets the offline mock report a missing test at all, so it is
    worth assembling from every place the pipeline records exportedness: the deleted
    public symbols the signals list, and any raw changed-symbol entry carrying
    ``is_exported`` / ``is_public``.
    """
    names = {str(name) for name in _sequence(signals, "deleted_public_symbols")}
    for name, entry in _raw_changed_symbols(signals, diff).items():
        if _value(entry, ("is_exported", "is_public", "public")):
            names.add(name)
    return names


def _signature(change: Any, key: str) -> str:
    """Read one side of a signature change, with a readable placeholder."""
    value = _value(change, (key, key.removeprefix("old_").removeprefix("new_")))
    text = str(value).strip() if value is not None else ""
    return text or "(unknown)"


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


def _int_or_none(value: Any) -> int | None:
    """Coerce to a positive int, or ``None``."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _sequence(obj: Any, name: str) -> list[Any]:
    """Read a list-ish field as a list, tolerating scalars and ``None``."""
    value = _value(obj, (name,))
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _iter(container: Any, names: Sequence[str]) -> list[Any]:
    """Return the first list-ish attribute from ``names``, or the container itself."""
    if container is None:
        return []
    if isinstance(container, (list, tuple, set, frozenset)):
        return list(container)
    for name in names:
        value = _value(container, (name,))
        if isinstance(value, (list, tuple, set, frozenset)):
            return list(value)
    return []


def _normalise(path: Any) -> str:
    """Normalise a path to the repository-relative POSIX form the analyzer emits."""
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")
