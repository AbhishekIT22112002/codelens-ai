# ADR-0005: Synchronous SQLAlchemy shared by the API and the workers

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

FastAPI encourages async endpoints. Celery workers are synchronous. Both need the same models,
the same repository (data-access) layer and the same session semantics.

## Decision

Use SQLAlchemy 2.0 in **synchronous** mode everywhere. FastAPI endpoints that touch the database
are declared with `def`, so Starlette runs them in its threadpool. Endpoints that only do network
I/O (LLM calls, GitHub calls) may be `async def`, and must not hold a `Session`.

## Consequences

- Exactly one session factory, one engine configuration, one transaction idiom
  (`get_db` dependency for HTTP, `session_scope()` context manager for tasks).
- The entire data-access layer is shared between the API and the workers with no duplication and
  no `greenlet` bridging.
- Throughput per API process is bounded by the threadpool rather than the event loop. For this
  workload — request handlers that issue a few short queries, with all heavy work pushed to
  Celery — that ceiling is far above what the product needs, and it is raised by adding processes.
- If a genuinely high-fanout async endpoint appears later, it can adopt an async engine locally
  without forcing the workers to change.

## Alternatives considered

- **Async SQLAlchemy everywhere** — best-in-class for the API, but Celery would then need
  `asyncio.run()` wrappers around every data-access call, or a parallel sync layer. That is two
  code paths for the least interesting part of the system.
- **Async API + sync workers with duplicated repositories** — rejected outright; two divergent
  implementations of tenant scoping is a security bug waiting to happen.
