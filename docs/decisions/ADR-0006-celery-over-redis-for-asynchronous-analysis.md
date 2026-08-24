# ADR-0006: Celery over Redis for asynchronous analysis

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

A webhook must return in milliseconds. A repository index can take minutes. GitHub retries
deliveries it considers failed, and a busy repository can produce several `synchronize` events
for the same PR within seconds.

## Decision

The webhook endpoint verifies the signature, persists the event, creates (or finds) an
`analysis_jobs` row and enqueues a Celery task on Redis, then returns 200. All analysis happens
in workers, across four queues: `analysis`, `indexing`, `publish`, `default`.

## Consequences

- `task_acks_late=True` plus `worker_prefetch_multiplier=1` means a task lost to a worker crash is
  redelivered rather than silently dropped, at the cost of requiring idempotent tasks (ADR-0007).
- Progress is observable: the job row carries `status`, `stage` and `progress`, streamed to the UI
  over SSE.
- Retries use exponential backoff with jitter and a bounded attempt count, after which the job
  moves to `DEAD_LETTER` rather than retrying forever.
- Separate queues let a slow full index avoid starving fast PR analyses, and let us scale the two
  independently.
- Redis is not a durable broker in the way RabbitMQ or SQS are. We accept that: the durable record
  is the `analysis_jobs` row in PostgreSQL, and `reap_stale_jobs` re-enqueues anything that was
  queued but never started.

## Alternatives considered

- **RQ / Dramatiq** — simpler, but weaker routing, scheduling and instrumentation.
- **arq / asyncio tasks in-process** — no isolation; one runaway parse would take the API down.
- **SQS + ECS** — the right answer at real scale, and a natural migration; unnecessary complexity
  for a system that must also run under `docker compose up`.
