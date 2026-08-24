# ADR-0011: Pluggable LLM and embedding providers, offline mock by default

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

The system must be runnable — end to end, including a demo — by someone who has cloned the repo
and has no API keys. It must also not fail closed in production when a provider has an outage.

## Decision

`LLMProvider` and `Embedder` are protocols with multiple implementations selected by
configuration. Defaults are `LLM_PROVIDER=mock` and `EMBEDDING_PROVIDER=hash`.
`MockLLMProvider` produces deterministic findings and summaries derived from the same evidence
bundle a real model would receive. `HashingEmbedder` produces deterministic hashed n-gram vectors.
A missing API key logs a warning and falls back to mock; it never raises.

## Consequences

- `docker compose up` gives a working product with zero credentials, which makes the project
  demonstrable and the tests hermetic and free.
- Provider swaps (OpenAI, Anthropic, a local model) are configuration, not code.
- Cost and latency are attributed per provider through the same metrics.
- Mock output is structurally realistic but not semantically smart; the mock is for wiring and
  tests, not for evaluating finding quality.

## Alternatives considered

- **Require an API key** — blocks the first-run experience and makes CI cost money.
- **Record/replay fixtures only** — good for tests, useless for an interactive demo.
