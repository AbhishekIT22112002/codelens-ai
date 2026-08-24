# ADR-0008: Deterministic analysis first, LLM second

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

The obvious build is: send the diff to an LLM and post what it says. That product is easy to build
and impossible to trust. A reviewer who is burned twice by a confidently wrong comment turns the
bot off permanently.

## Decision

The LLM is an *explanation and prioritisation* layer over evidence produced by deterministic
analysis. The pipeline is fixed:

    diff -> changed symbols -> dependency graph traversal -> static analysis -> test analysis
         -> deterministic risk score -> evidence bundle -> LLM -> structured findings -> filter

The LLM receives an evidence bundle (changed signatures, resolved callers with file:line, existing
tests, tool findings, churn) and must emit structured JSON whose `evidence` entries are checked
back against that bundle. It never invents a caller: callers come from the graph.

## Consequences

- Answers cite real `file:line` locations because the citations originate from the parser, not the
  model.
- The system degrades gracefully: with `LLM_PROVIDER=mock` it still produces a risk score, a blast
  radius and rule-based findings. The AI is additive, not load-bearing.
- Model choice becomes a swappable detail rather than an architectural commitment.
- We give up on classes of insight only a model could find from raw code. That is a deliberate
  precision-over-recall trade (ADR-0009).
- It answers the interview question directly: hallucinations are prevented by construction,
  because the model is not the source of facts.

## Alternatives considered

- **LLM-first with RAG only** — better recall, but no way to distinguish a real caller from a
  plausible one.
- **Pure static analysis, no LLM** — accurate and unreadable; a reviewer wants the *why*.
