# ADR-0007: Idempotency keyed on (job type, repository, head SHA, base SHA)

- **Status:** Accepted
- **Date:** 2026-08-25
- **Deciders:** CodeLens engineering

## Context

GitHub redelivers webhooks. Users click "re-analyse". `pull_request.synchronize` fires on every
push. Celery redelivers tasks acked late. Any of these can produce duplicate analyses of the exact
same code, which wastes LLM spend and produces duplicate PR comments.

## Decision

Every analysis has an `idempotency_key` = SHA-256 of `(job_type, repository_id, commit_sha,
base_sha)`, stored with a unique constraint on `analysis_jobs`. `get_or_create_job()` returns
`(job, created)`. A duplicate request returns the existing job instead of creating a new one.
Concurrently, a Redis `SET NX PX` lock on `repository_id + head_sha` guarantees only one worker
executes a given analysis at a time. `pr_analyses` additionally carries
`UNIQUE(pull_request_id, head_sha)`.

## Consequences

- The webhook handler is safe to call any number of times; GitHub's at-least-once delivery becomes
  effectively-once processing.
- A new push to a PR produces a new head SHA and therefore legitimately a new analysis.
- Re-running a completed analysis requires an explicit `force` flag, which mints a new job rather
  than mutating the old one — the history stays auditable.
- The lock needs a TTL and an owner token so a crashed worker cannot wedge a repository; expiry is
  handled by `reap_stale_jobs`.

## Alternatives considered

- **Dedupe on the Celery task id** — only covers broker-level duplicates, not GitHub redelivery or
  user-initiated re-runs.
- **No dedupe, tolerate duplicates** — duplicate inline comments on a PR is precisely the "noisy
  bot" failure mode the product exists to avoid (ADR-0009).
