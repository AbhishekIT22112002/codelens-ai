# ADR-0001: Record architecture decisions

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

CodeLens spans static analysis, graph algorithms, distributed job processing, retrieval-augmented
generation, machine learning and a GitHub integration. Most of the engineering value is in the
*trade-offs*, not the line count, and those trade-offs are invisible once the code is written.

## Decision

Every load-bearing decision is recorded as a numbered ADR in `docs/decisions/`, using this
template: Context, Decision, Consequences, Alternatives considered. An ADR is immutable once
accepted; a reversal is a new ADR that supersedes it.

## Consequences

- The reasoning survives the author's memory and can be interrogated in review.
- "Why PostgreSQL and not Neo4j?" has a written, defensible answer (ADR-0003).
- Slight overhead per decision; we only write ADRs for choices that are expensive to reverse.

## Alternatives considered

- **Comments in code** — invisible at the architecture level, and lost when the code moves.
- **A single design doc** — drifts, and mixes settled decisions with speculation.
