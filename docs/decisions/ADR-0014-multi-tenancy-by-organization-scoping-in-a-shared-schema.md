# ADR-0014: Multi-tenancy by organization scoping in a shared schema

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

The product stores customers' source code and architecture. Cross-tenant leakage is the worst
failure this system can have, and it would leak through the *retrieval* path as easily as the SQL
path — an LLM prompt built from another organisation's code.

## Decision

Single database, shared schema, every tenant-owned row reachable from `organizations`. Enforcement
is structural rather than by convention:

- Every repository-scoped data-access function takes an `organization_id` and filters on it.
- HTTP handlers never accept a bare `repository_id`; they resolve it through
  `deps.get_repository_for_user`, which joins on the caller's organisation and raises 404 (not
  403) for a foreign id, so ids cannot be probed.
- Qdrant payloads carry `organization_id` and every search filters on it (ADR-0010).
- Celery tasks carry the organisation id and re-resolve it inside the task.

## Consequences

- One schema to migrate and one connection pool; operationally simple.
- The isolation guarantee rests on code discipline, so it is tested explicitly: the suite includes
  cross-tenant access tests for every repository-scoped endpoint.
- A clean upgrade path exists to PostgreSQL row-level security, and beyond that to a
  schema-per-tenant or database-per-tenant model, without changing the domain model.

## Alternatives considered

- **Schema per tenant** — stronger isolation, painful migrations, poor fit for a self-serve GitHub
  App where installations arrive unattended.
- **Database per tenant** — strongest isolation, unjustifiable operational cost at this stage.
