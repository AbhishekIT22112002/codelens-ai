# ADR-0002: Monorepo with independently installable Python packages

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

The system has four Python deliverables (API, Celery workers, the analysis engine, the ML
pipeline) and one TypeScript deliverable. The analysis engine is the part most likely to be
reused — in a future CLI, a GitHub Action, or a VS Code extension.

## Decision

A single Git repository containing `backend/`, `analyzer/`, `ml/`, `frontend/`,
`infrastructure/` and `docs/`. `analyzer/` and `ml/` are real installable packages
(`codelens-analyzer`, `codelens-ml`) with their own `pyproject.toml`; `backend/` depends on them
and installs them into its image. **The analyzer must never import `app.*`.** That one-way
dependency rule is enforced by review and by the analyzer's tests, which run with the backend
absent.

## Consequences

- Atomic cross-cutting changes: one commit can change a dataclass and every consumer.
- The engine can be extracted or published later without untangling it from FastAPI.
- The backend Docker build context must be the repository root so it can `COPY analyzer/ ml/`.
- CI must run three separate test suites with three dependency sets.

## Alternatives considered

- **Polyrepo** — realistic for a large org, but here it would mean version-bumping the analyzer
  for every schema tweak, on a project where the schema is still moving weekly.
- **One flat Python package** — simplest, but it would let the analyzer reach into ORM models and
  quietly become unextractable.
