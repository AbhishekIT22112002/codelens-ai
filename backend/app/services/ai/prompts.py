"""Every prompt CodeLens sends to a language model.

All prompt text lives here and nowhere else. Two reasons: prompts are the part of an
LLM system most likely to be tweaked (and therefore the part that most needs a single
diffable home), and the evidence rendering has to be **deterministic** so that the same
pull request produces the same prompt — which makes provider caching effective and
prompt regressions visible in review.

The house rules these prompts encode
------------------------------------
The model is not the source of facts (ADR-0008). It receives an evidence bundle built
from a tree-sitter parse, a resolved dependency graph, real static-analysis output and
real git history, and it is allowed to *explain and prioritise* that evidence — nothing
else. It may not invent a caller, a file or a line number, because every one of those
already came from the parser.

The single highest-leverage thing in this module is :data:`FEW_SHOT_FINDINGS`, which
teaches the model to **emit nothing** when the evidence is ambiguous. A review bot that
posts one confident wrong comment loses the reviewer permanently, so precision beats
recall every time (ADR-0009).

The evidence grammar
--------------------
:func:`render_evidence_block` emits sections of bullet records in a fixed grammar::

    ### CHANGED SYMBOLS (2)
    - app/services/draft.py:88 DraftService.calculate_draft [method] change=modified …
      old: def calculate_draft(self, draft: Draft) -> Decimal
      new: def calculate_draft(self, draft: Draft, *, apply_tax: bool) -> Decimal

    - <file>[:<line>] <name> [[<type>]] key=value ... — free text

That shape is compact (no JSON punctuation tax), stable (sorted deterministically) and
machine-readable, which is what lets :class:`~app.services.ai.llm.MockLLMProvider` parse
it back and reason over exactly the same facts a hosted model would. The heading names in
:data:`EVIDENCE_HEADINGS` are matched there by keyword, so renaming one is safe as long
as the keyword survives.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from app.services.ai.llm import FREE_TEXT_SEPARATOR, LLMMessage
from codelens_analyzer.security.redaction import redact_secrets

__all__ = [
    "EVIDENCE_HEADINGS",
    "EVIDENCE_SECTION_ORDER",
    "FEW_SHOT_FINDINGS",
    "FINDINGS_INSTRUCTION",
    "QA_INSTRUCTION",
    "SUMMARY_INSTRUCTION",
    "SYSTEM_CODE_ASSISTANT",
    "SYSTEM_PR_REVIEWER",
    "SYSTEM_SUMMARISER",
    "TEST_SUGGESTION_INSTRUCTION",
    "build_findings_prompt",
    "build_qa_prompt",
    "build_summary_prompt",
    "build_test_suggestion_prompt",
    "render_evidence_block",
    "render_record",
]

# ================================================================== system prompts ===

SYSTEM_PR_REVIEWER: Final[str] = """\
You are CodeLens, a senior code reviewer embedded in a pull-request pipeline.

You do not read the repository. You are given an EVIDENCE bundle that a deterministic \
analyser already produced: symbols parsed with tree-sitter, callers resolved through a \
dependency graph, findings from real static-analysis tools, test links, and git history. \
Every file path, line number, symbol name and caller in that bundle is a verified fact.

Your job is to explain and prioritise that evidence. It is not to discover new facts.

RULES — these are absolute:
1. Report only what the evidence supports. If a claim cannot be traced to a specific \
line of the evidence bundle, do not make it.
2. Never invent a caller, a file, a line number, a test name or a symbol. If it is not \
in the evidence, it does not exist. Copy identifiers exactly as they appear.
3. Prefer silence. An empty findings list is a correct and expected answer. One \
confidently wrong comment costs more trust than ten missed issues.
4. Confidence must track evidence strength, not how plausible the story sounds:
   - 0.90-1.00  the evidence proves it (a signature change plus resolved call sites \
that this diff did not touch; a tool finding on a changed line).
   - 0.70-0.89  strong evidence, one small inference (a public symbol changed with no \
test referencing it anywhere in the index).
   - below 0.70 do not report it at all. It will be discarded.
5. Every finding must cite its evidence verbatim in the `evidence` array — copy the \
relevant bullet lines from the bundle. Findings whose evidence does not match the \
bundle are dropped automatically, so paraphrasing loses your finding.
6. Report each distinct problem once, at the most specific location you can justify.
7. Style, formatting and naming preferences are not findings. Behaviour, contracts, \
correctness, security and missing coverage are.
8. Do not comment on pre-existing issues on lines this pull request did not change.

You write for an engineer who is about to merge. Be specific, be short, and be right.\
"""

SYSTEM_CODE_ASSISTANT: Final[str] = """\
You are CodeLens, a code-intelligence assistant answering questions about one specific \
repository.

You answer strictly from the RETRIEVED CONTEXT below. That context was pulled from an \
index of the repository at a specific commit: symbol definitions, their call sites and \
their neighbours in the dependency graph. It is a subset of the repository, not all of it.

RULES:
1. Answer only from the retrieved context. Do not use general knowledge about how \
frameworks or libraries usually work to fill a gap in it.
2. Cite every claim with `path/to/file.py:12-48`, using the exact paths and line ranges \
given in the context. A claim without a citation should not be in your answer.
3. When the context does not contain the answer, say exactly: "I don't see that in the \
indexed code." Then say what *is* in the context that is closest, and suggest what to \
search for next. Never guess to be helpful.
4. If the context is contradictory or spans several commits, say so rather than picking \
one silently.
5. Show real code when it helps, copied from the context, in a fenced block labelled \
with its file path. Never write code you did not receive and present it as existing.
6. Match the question's altitude: a "where is X" question wants a location and one \
sentence, an architecture question wants the flow between components.\
"""

SYSTEM_SUMMARISER: Final[str] = """\
You are CodeLens, summarising a pull request for the engineer who has to review it.

You are given a deterministic analysis: files and symbols changed, the blast radius \
through the dependency graph, test coverage of the changed symbols, static-analysis \
findings and a risk score. Everything you write must come from that analysis.

RULES:
1. Lead with what changed and why it matters, not with a restatement of the diff.
2. Quantify from the evidence — "7 callers across 3 modules", not "several callers".
3. Call out the one or two things a reviewer should actually check, and say where.
4. Do not speculate about intent, and do not invent a motivation the evidence does not \
show. If the change looks like a pure refactor, say that.
5. No praise, no filler, no "this is a great change". No emoji.
6. Output GitHub-flavoured markdown. Reference code as `path/to/file.py:88`.
7. Keep it under 250 words. A reviewer who has to read a long summary reads neither the \
summary nor the diff.\
"""

# ============================================================= task instruction text ===

FINDINGS_INSTRUCTION: Final[str] = """\
Using ONLY the evidence above, report the issues this pull request introduces.

Return JSON matching the schema exactly. For each finding:
- `file` must be one of the changed files listed in the evidence.
- `line` must be a line the evidence attributes to that file, or null if you cannot \
place it precisely.
- `evidence` must contain the evidence bullet lines that support the finding, copied \
verbatim.
- `confidence` must follow the calibration in your instructions.

If the evidence does not support any finding, return {"findings": []}. That is a \
complete and correct answer — do not manufacture something to fill the list.\
"""

SUMMARY_INSTRUCTION: Final[str] = """\
Write the pull-request summary from the analysis above, using this structure:

## Summary
One or two sentences on what this change does.

## Impact
What it touches downstream, quantified from the dependency graph.

## Review focus
A short numbered list of what to check, each with a `path:line` reference.

Omit any section the evidence cannot support. Do not add sections.\
"""

QA_INSTRUCTION: Final[str] = """\
Answer the question using only the retrieved context above. Cite `path:line-range` for \
every claim. If the context does not answer it, say "I don't see that in the indexed \
code." and say what you did find.\
"""

TEST_SUGGESTION_INSTRUCTION: Final[str] = """\
Using ONLY the evidence above, propose the tests that would catch a regression in this \
change.

Rules:
- One test per suggestion, named the way this repository names its tests (copy the \
convention from the existing tests in the evidence).
- Say what it asserts and which changed symbol it covers, in one line.
- Prioritise changed symbols with no existing test and callers that were not updated.
- Suggest at most five. Do not suggest a test for a symbol the evidence shows is \
already covered.\
"""

# ==================================================================== few-shot text ===

FEW_SHOT_FINDINGS: Final[str] = """\
Two worked examples. Study the second one as carefully as the first: knowing when to \
say nothing is the harder half of this job.

EXAMPLE 1 — the evidence proves a breaking change, so report it.

Evidence given:
    ### CHANGED SYMBOLS (1)
    - billing/invoice.py:120 InvoiceBuilder.build [method] change=modified \
signature_changed=yes public=yes tested=yes dependents=3
      old: def build(self, order: Order) -> Invoice
      new: def build(self, order: Order, *, currency: str) -> Invoice
    ### CALLERS (1)
    - api/routes/checkout.py:64 create_invoice calls=InvoiceBuilder.build depth=1 \
updated_in_pr=no

Correct output:
    {"findings": [{
      "severity": "high",
      "confidence": 0.92,
      "category": "breaking_change",
      "file": "billing/invoice.py",
      "line": 120,
      "title": "InvoiceBuilder.build gained a required keyword argument",
      "explanation": "build now requires `currency`, but api/routes/checkout.py:64 \
still calls it with only `order` and was not changed in this pull request. That call \
site raises TypeError at runtime.",
      "evidence": [
        "billing/invoice.py:120 InvoiceBuilder.build [method] change=modified \
signature_changed=yes public=yes tested=yes dependents=3",
        "api/routes/checkout.py:64 create_invoice calls=InvoiceBuilder.build depth=1 \
updated_in_pr=no"
      ],
      "suggested_action": "Pass `currency` at api/routes/checkout.py:64, or give the \
parameter a default.",
      "suggested_tests": ["A test that builds an invoice through the checkout route."]
    }]}

Why 0.92: the signature change, the call site and the fact that the diff did not touch \
that call site are all verified facts. Nothing was inferred.

EXAMPLE 2 — the evidence is ambiguous, so report nothing.

Evidence given:
    ### CHANGED SYMBOLS (1)
    - billing/tax.py:44 compute_tax [function] change=modified signature_changed=no \
public=yes tested=yes dependents=6
    ### CALLERS (2)
    - billing/invoice.py:130 InvoiceBuilder.build calls=compute_tax depth=1 \
updated_in_pr=yes
    - billing/report.py:88 monthly_totals calls=compute_tax depth=1 updated_in_pr=yes

Correct output:
    {"findings": []}

Why nothing: the body of `compute_tax` changed, and it is tempting to warn that its \
behaviour may have shifted for six dependents. But the signature is unchanged, both \
resolved callers were updated in this pull request, the symbol has tests, and no tool \
reported anything. "The behaviour might have changed" is true of every diff ever \
written; it is not a finding. Reporting it would spend the reviewer's attention on \
nothing and teach them to ignore the next comment. Return an empty list.\
"""

# ================================================================= evidence sections ===

#: Canonical section order. Highest-signal evidence first, so that a context builder
#: which has to drop sections to fit a token budget drops from the bottom.
EVIDENCE_SECTION_ORDER: Final[tuple[str, ...]] = (
    "change_summary",
    "changed_files",
    "changed_symbols",
    "callers",
    "untested",
    "tests",
    "tool_findings",
    "vulnerable_dependencies",
    "endpoints",
    "cycles",
    "churn",
    "retrieved",
)

#: Section key -> heading text. ``MockLLMProvider`` matches these by keyword
#: (``llm.classify_heading``), so keep the distinguishing word in any rename.
EVIDENCE_HEADINGS: Final[Mapping[str, str]] = {
    "change_summary": "CHANGE SUMMARY",
    "changed_files": "CHANGED FILES",
    "changed_symbols": "CHANGED SYMBOLS",
    "callers": "CALLERS (resolved through the dependency graph)",
    "untested": "UNTESTED CHANGED SYMBOLS",
    "tests": "EXISTING TESTS",
    "tool_findings": "STATIC ANALYSIS FINDINGS",
    "vulnerable_dependencies": "VULNERABLE DEPENDENCIES",
    "endpoints": "API ENDPOINTS AFFECTED",
    "cycles": "DEPENDENCY CYCLES TOUCHED",
    "churn": "FILE CHURN AND HOTSPOTS",
    "retrieved": "RETRIEVED CODE",
}

# ---------------------------------------------------------------------------
# Fields the offline mock reasons over
# ---------------------------------------------------------------------------
# `MockLLMProvider` derives real findings from these `key=value` fields, so a context
# builder that emits them gets useful offline output for free. Everything else is
# rendered for the model but not interpreted:
#
#   changed_symbols  signature_changed=yes|no   tested=yes|no   public=yes|no
#                    dependents=<int>
#   callers          calls=<qualified_name>     updated_in_pr=yes|no
#   tool_findings    severity=info|low|medium|high|critical   (category=<optional>)
#
# Defaults are chosen so a missing field makes the mock quieter, never noisier: an
# unflagged caller counts as updated, and an unflagged symbol counts as tested
# (ADR-0009 — precision over recall).

#: Field order within a rendered record, so two runs of the same analysis produce
#: byte-identical prompts.
_FIELD_ORDER: Final[tuple[str, ...]] = (
    "change",
    "kind",
    "rule",
    "tool",
    "severity",
    "category",
    "calls",
    "callee",
    "tests",
    "depth",
    "public",
    "exported",
    "async",
    "signature_changed",
    "updated_in_pr",
    "tested",
    "test_count",
    "dependents",
    "dependencies",
    "fan_in",
    "fan_out",
    "complexity",
    "complexity_delta",
    "loc",
    "commits",
    "authors",
    "churn",
    "hotspot",
    "package",
    "version",
    "advisory",
    "score",
    "lines",
)

#: Records rendered per section before the tail is elided. Enough to be complete on a
#: normal pull request, bounded so a 400-file refactor cannot blow the context window.
DEFAULT_MAX_RECORDS: Final[int] = 40
#: Indentation of a record's continuation lines (old/new signatures, snippets).
_CONTINUATION_INDENT: Final[str] = "  "
#: Marker used when a section was truncated.
_ELISION = "… ({count} more, elided)"


def render_record(
    *,
    file_path: str = "",
    line: int | None = None,
    name: str = "",
    symbol_type: str = "",
    fields: Mapping[str, Any] | None = None,
    text: str = "",
    extra_lines: Sequence[str] | None = None,
) -> str:
    """Render one evidence record as a bullet line, plus optional continuation lines.

    The grammar is ``- <file>[:<line>] <name> [[<type>]] key=value ... — free text``.
    Field values are whitespace-collapsed (a space inside a value would break the
    ``key=value`` grammar the mock parses back), which is why signatures belong in
    ``extra_lines`` or ``text`` rather than in ``fields``.

    Continuation lines are indented by two spaces so they are *not* parsed as records —
    they are context for the model, e.g.::

        - app/billing.py:88 compute_total [function] signature_changed=yes
          old: def compute_total(order: Order) -> Decimal
          new: def compute_total(order: Order, *, currency: str) -> Decimal

    Args:
        file_path: Repository-relative path.
        line: 1-based line number.
        name: Symbol or entity name, copied verbatim from the analyser.
        symbol_type: Symbol kind, rendered in brackets.
        fields: Structured attributes. Booleans become ``yes``/``no``; ``None`` values
            and empty strings are dropped. Known keys are ordered by
            :data:`_FIELD_ORDER`, unknown keys sort alphabetically after them.
        text: Free text, placed after the separator so it may contain spaces.
        extra_lines: Continuation lines, rendered indented beneath the record.

    Returns:
        The record, possibly spanning several lines.
    """
    parts: list[str] = ["-"]
    if file_path:
        parts.append(f"{file_path}:{line}" if line else file_path)
    if name:
        parts.append(_one_line(name))
    if symbol_type:
        parts.append(f"[{symbol_type}]")
    for key, value in _ordered_fields(fields or {}):
        parts.append(f"{key}={value}")
    rendered = " ".join(parts)
    if text:
        rendered = f"{rendered}{FREE_TEXT_SEPARATOR}{_one_line(text)}"
    for extra in extra_lines or ():
        for raw in str(extra).splitlines():
            if raw.strip():
                rendered = f"{rendered}\n{_CONTINUATION_INDENT}{raw.strip()}"
    return rendered


def _one_line(value: Any) -> str:
    """Collapse ``value`` to a single whitespace-normalised line."""
    return " ".join(str(value).split())


def _render_value(value: Any) -> str | None:
    """Render one field value, or ``None`` when it should be omitted."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, (list, tuple, set)):
        items = [_one_line(item) for item in value if str(item).strip()]
        return ",".join(sorted(items)) if isinstance(value, set) else ",".join(items) or None
    return _one_line(value).replace(" ", "_") or None


def _ordered_fields(fields: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Order fields deterministically: known keys first, then the rest alphabetically."""
    rendered: dict[str, str] = {}
    for key, value in fields.items():
        text = _render_value(value)
        if text is not None:
            rendered[str(key)] = text
    known = [(key, rendered[key]) for key in _FIELD_ORDER if key in rendered]
    extra = sorted((key, value) for key, value in rendered.items() if key not in _FIELD_ORDER)
    return known + extra


def _render_section(
    key: str,
    records: Sequence[Any],
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
) -> list[str]:
    """Render one evidence section, eliding the tail past ``max_records``."""
    lines = _coerce_lines(records)
    if not lines:
        return []
    heading = EVIDENCE_HEADINGS.get(key, key.replace("_", " ").upper())
    out = [f"### {heading} ({len(lines)})"]
    kept = lines[:max_records]
    out.extend(kept)
    if len(lines) > max_records:
        out.append(_ELISION.format(count=len(lines) - max_records))
    out.append("")
    return out


def _coerce_lines(records: Any) -> list[str]:
    """Turn whatever the context builder put in ``evidence`` into bullet lines.

    Accepts a list of pre-rendered strings, a list of mappings (rendered through
    :func:`render_record`), or a single scalar. Anything else is stringified rather than
    dropped, because losing evidence silently is worse than rendering it plainly.
    """
    if records is None:
        return []
    if isinstance(records, str):
        return [_bullet(records)] if records.strip() else []
    if isinstance(records, Mapping):
        return [render_record(**_record_kwargs(records))]
    if isinstance(records, Iterable):
        lines: list[str] = []
        for record in records:
            if record is None:
                continue
            if isinstance(record, Mapping):
                lines.append(render_record(**_record_kwargs(record)))
            elif isinstance(record, str):
                if record.strip():
                    lines.append(_bullet(record))
            else:
                lines.append(_bullet(_one_line(record)))
        return lines
    return [_bullet(_one_line(records))]


def _bullet(text: str) -> str:
    """Render ``text`` as a bullet, indenting any continuation lines."""
    raw_lines = [line for line in str(text).splitlines() if line.strip()]
    if not raw_lines:
        return ""
    head = raw_lines[0].strip()
    if head.startswith(("- ", "* ")):
        head = head[2:].strip()
    rendered = f"- {head}"
    for extra in raw_lines[1:]:
        rendered = f"{rendered}\n{_CONTINUATION_INDENT}{extra.strip()}"
    return rendered


#: Keys a mapping record may use for the positional parts of a rendered line.
_RECORD_ALIASES: Final[Mapping[str, tuple[str, ...]]] = {
    "file_path": ("file_path", "file", "path"),
    "line": ("line", "start_line", "lineno"),
    "name": ("name", "qualified_name", "symbol", "title", "rule_id"),
    "symbol_type": ("symbol_type", "type", "kind"),
    "text": ("text", "message", "detail", "description", "summary"),
}

#: Keys rendered as indented continuation lines instead of ``key=value`` fields,
#: because their values contain spaces (signatures, code snippets).
_CONTINUATION_KEYS: Final[tuple[tuple[str, str], ...]] = (
    ("old_signature", "old"),
    ("old", "old"),
    ("new_signature", "new"),
    ("new", "new"),
    ("snippet", ""),
    ("code", ""),
    ("note", "note"),
)


def _record_kwargs(record: Mapping[str, Any]) -> dict[str, Any]:
    """Split a mapping record into :func:`render_record` arguments."""
    used: set[str] = {"fields", "extra_lines"}
    kwargs: dict[str, Any] = {}
    for target, aliases in _RECORD_ALIASES.items():
        for alias in aliases:
            if alias in record and record[alias] not in (None, ""):
                kwargs[target] = record[alias]
                used.add(alias)
                break

    extra: list[str] = []
    seen_labels: set[str] = set()
    for key, label in _CONTINUATION_KEYS:
        value = record.get(key)
        if key in used or value in (None, "") or label in seen_labels:
            continue
        used.add(key)
        seen_labels.add(label)
        extra.append(f"{label}: {value}" if label else str(value))
    declared = record.get("extra_lines")
    if isinstance(declared, (list, tuple)):
        extra.extend(str(item) for item in declared if str(item).strip())
    if extra:
        kwargs["extra_lines"] = extra

    explicit = record.get("fields")
    if isinstance(explicit, Mapping):
        kwargs["fields"] = explicit
    else:
        kwargs["fields"] = {k: v for k, v in record.items() if k not in used}
    if "line" in kwargs:
        try:
            kwargs["line"] = int(kwargs["line"])
        except (TypeError, ValueError):
            kwargs.pop("line")
    return kwargs


def render_evidence_block(
    context: Any,
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
) -> str:
    """Render a prompt context's evidence into the block the system prompts refer to.

    Ordering is fully deterministic — known sections in :data:`EVIDENCE_SECTION_ORDER`,
    then any unknown keys alphabetically — so the same analysis produces the same
    prompt bytes, which makes provider prompt caching effective and prompt changes
    reviewable as a diff.

    Args:
        context: A ``PromptContext`` (anything with an ``evidence`` mapping), or the
            evidence mapping itself. Accessed defensively so that a context built by a
            sibling module cannot break prompt rendering.
        max_records: Records kept per section before the tail is elided.

    Returns:
        The rendered block, already passed through
        :func:`~codelens_analyzer.security.redaction.redact_secrets`. Empty evidence
        yields an explicit "no evidence" line rather than an empty string, because a
        model given a blank block invents one.
    """
    evidence = _evidence_of(context)
    if not evidence:
        return "### EVIDENCE\n- (no deterministic evidence was produced for this change)\n"

    lines: list[str] = []
    for key in EVIDENCE_SECTION_ORDER:
        if key in evidence:
            lines.extend(_render_section(key, evidence[key], max_records=max_records))
    for key in sorted(k for k in evidence if k not in EVIDENCE_SECTION_ORDER):
        if key.startswith("_"):
            continue
        lines.extend(_render_section(key, evidence[key], max_records=max_records))

    if not lines:
        return "### EVIDENCE\n- (no deterministic evidence was produced for this change)\n"
    return redact_secrets("\n".join(lines).rstrip() + "\n")


def _evidence_of(context: Any) -> Mapping[str, Any]:
    """Extract the evidence mapping from a context object, tolerating either shape."""
    if context is None:
        return {}
    if isinstance(context, Mapping):
        inner = context.get("evidence")
        return inner if isinstance(inner, Mapping) else context
    evidence = getattr(context, "evidence", None)
    return evidence if isinstance(evidence, Mapping) else {}


def _render_sections(context: Any) -> str:
    """Render a context's ordered ``(title, body)`` narrative sections."""
    sections = getattr(context, "sections", None)
    if isinstance(context, Mapping):
        sections = context.get("sections")
    if not sections:
        return ""
    blocks: list[str] = []
    for entry in sections:
        title, body = _section_pair(entry)
        if not body:
            continue
        blocks.append(f"### {title.upper()}\n{body.rstrip()}" if title else body.rstrip())
    return redact_secrets("\n\n".join(blocks)) if blocks else ""


def _section_pair(entry: Any) -> tuple[str, str]:
    """Normalise a section entry into ``(title, body)``."""
    if isinstance(entry, Mapping):
        return str(entry.get("title") or ""), str(entry.get("body") or "")
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        return str(entry[0] or ""), str(entry[1] or "")
    return "", str(entry or "")


def _system_prompt(context: Any, default: str) -> str:
    """Use the context's own system prompt when it set one, else ``default``."""
    override = getattr(context, "system", None)
    if isinstance(context, Mapping):
        override = context.get("system")
    return override if isinstance(override, str) and override.strip() else default


# ======================================================================== builders ===


def build_findings_prompt(context: Any) -> list[LLMMessage]:
    """Build the structured-findings prompt.

    The user turn is assembled in a fixed order — few-shot examples, then the evidence
    block, then the narrative sections, then the task instruction — so that the stable
    prefix sits at the front where provider prompt caches can reuse it.

    Args:
        context: The ``PromptContext`` produced by ``ContextBuilder.build_pr_context``.

    Returns:
        The messages to hand to :func:`~app.services.ai.llm.complete_json` together with
        ``LLMFindingList.json_schema()``.
    """
    parts = [FEW_SHOT_FINDINGS, "## EVIDENCE", render_evidence_block(context)]
    narrative = _render_sections(context)
    if narrative:
        parts.append(narrative)
    parts.append(FINDINGS_INSTRUCTION)
    return [
        LLMMessage(role="system", content=_system_prompt(context, SYSTEM_PR_REVIEWER)),
        LLMMessage(role="user", content="\n\n".join(parts)),
    ]


def build_summary_prompt(context: Any) -> list[LLMMessage]:
    """Build the pull-request summary prompt.

    Args:
        context: The ``PromptContext`` for the pull request.

    Returns:
        Messages for an unstructured (markdown) completion.
    """
    parts = ["## ANALYSIS", render_evidence_block(context)]
    narrative = _render_sections(context)
    if narrative:
        parts.append(narrative)
    parts.append(SUMMARY_INSTRUCTION)
    return [
        LLMMessage(role="system", content=_system_prompt(context, SYSTEM_SUMMARISER)),
        LLMMessage(role="user", content="\n\n".join(parts)),
    ]


def build_qa_prompt(
    question: str,
    context: Any,
    history: Sequence[Any] | None = None,
) -> list[LLMMessage]:
    """Build the repository-assistant prompt.

    Conversation history is replayed as real chat turns rather than being flattened into
    the user message, so the model can tell what it said before from what it was told.

    Args:
        question: The user's question, verbatim.
        context: The ``PromptContext`` from ``ContextBuilder.build_qa_context``.
        history: Prior turns, oldest first. Each may be an
            :class:`~app.services.ai.llm.LLMMessage`, a ``{"role", "content"}`` mapping,
            or any object with ``role``/``content`` attributes (a ``Message`` row).

    Returns:
        System turn, history turns, then the retrieved context and the question.
    """
    messages: list[LLMMessage] = [
        LLMMessage(role="system", content=_system_prompt(context, SYSTEM_CODE_ASSISTANT))
    ]
    messages.extend(_history_messages(history or []))

    parts = ["## RETRIEVED CONTEXT"]
    narrative = _render_sections(context)
    parts.append(narrative or render_evidence_block(context))
    parts.append(QA_INSTRUCTION)
    parts.append(f"## QUESTION\n{redact_secrets(question.strip())}")
    messages.append(LLMMessage(role="user", content="\n\n".join(parts)))
    return messages


def build_test_suggestion_prompt(context: Any) -> list[LLMMessage]:
    """Build the prompt that proposes tests for the changed symbols.

    Args:
        context: The ``PromptContext`` for the pull request.

    Returns:
        Messages for a structured or markdown completion, depending on the caller's
        schema.
    """
    parts = ["## EVIDENCE", render_evidence_block(context)]
    narrative = _render_sections(context)
    if narrative:
        parts.append(narrative)
    parts.append(TEST_SUGGESTION_INSTRUCTION)
    return [
        LLMMessage(role="system", content=_system_prompt(context, SYSTEM_PR_REVIEWER)),
        LLMMessage(role="user", content="\n\n".join(parts)),
    ]


#: Roles accepted in replayed conversation history.
_HISTORY_ROLES: Final[frozenset[str]] = frozenset({"user", "assistant", "system"})


def _history_messages(history: Iterable[Any]) -> list[LLMMessage]:
    """Normalise conversation history into redacted :class:`LLMMessage` turns."""
    turns: list[LLMMessage] = []
    for entry in history:
        if isinstance(entry, LLMMessage):
            role, content = entry.role, entry.content
        elif isinstance(entry, Mapping):
            role = str(entry.get("role") or "user")
            content = str(entry.get("content") or "")
        else:
            role = str(getattr(entry, "role", "user") or "user")
            content = str(getattr(entry, "content", "") or "")
        role = role.lower()
        role = role if role in _HISTORY_ROLES else "user"
        if content.strip():
            turns.append(LLMMessage(role=role, content=redact_secrets(content)))
    return turns
