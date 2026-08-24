# ADR-0010: Qdrant for semantic retrieval, with hybrid search

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

"Where is authentication handled?" is not answerable by symbol-name search. Retrieval must be
scoped to one repository at one commit, and must never leak another tenant's code into a prompt.

## Decision

Embed one chunk per symbol into Qdrant, with a payload of `organization_id`, `repository_id`,
`repository_version_id`, `commit_sha`, `file_path`, `qualified_name` and `language`. Every query
applies a payload filter on organization and repository version. Retrieval is **hybrid**: exact
symbol lookup, vector search and graph expansion of the top hits, fused with reciprocal rank
fusion.

## Consequences

- Tenant isolation is enforced in the vector store, not just in SQL (ADR-0014).
- Version-scoped payloads let us keep several indexed commits and drop old ones by filter.
- Hybrid retrieval fixes the two failure modes of pure vector search: exact identifiers, and
  neighbours that are relevant structurally rather than textually.
- A third datastore to operate. It is optional at runtime: if Qdrant is unreachable, vector search
  returns empty and retrieval falls back to symbol and keyword search.

## Alternatives considered

- **pgvector** — one fewer service, and genuinely tempting. Rejected for now because payload
  filtering plus HNSW tuning is more ergonomic in Qdrant and the collection lifecycle
  (drop-by-version) is cleaner. This is the most likely decision to be revisited.
- **In-memory FAISS** — no persistence, no filtering, no multi-process sharing.
