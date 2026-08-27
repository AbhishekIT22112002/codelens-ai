/**
 * Indexing, jobs and job history — `app/api/v1/analysis.py` and `app/api/v1/jobs.py`.
 *
 * Analysis is never awaited over HTTP. {@link analyzeRepository} enqueues work and answers
 * **202** with a {@link Job}; progress arrives either through `subscribeToJob` (the SSE
 * stream, in `api/client.ts`) or by polling {@link job} at `POLL_INTERVAL_MS`. Stop as soon
 * as `status` is terminal — `completed`, `failed`, `cancelled` or `dead_letter`; the
 * helpers in `@/lib/constants` (`isTerminalJobStatus`, `JOB_STAGES`, `jobStageIndex`) turn
 * a status into a stage position for the progress UI.
 *
 * `POST /pull-requests/{id}/analyze` also returns a `Job` but lives in `pullRequests.ts`
 * with the rest of that resource.
 */

import { get, post } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
import type {
  AnalyzeRequest,
  Job,
  JobListParams,
  Page,
  RepositoryVersion,
  UUID,
} from "@/types";

/**
 * `POST /repositories/{id}/analyze` — index a commit. Answers 202.
 *
 * Pin the commit with `sha`, resolve a branch or tag with `ref`, or omit both for the
 * default branch. Without `force` the call is idempotent: an already-indexed commit
 * returns the existing job rather than doing the work twice. 409 means an analysis of the
 * same commit is already in flight.
 */
export async function analyzeRepository(
  repositoryId: UUID,
  body?: AnalyzeRequest,
): Promise<Job> {
  return post<Job>(ENDPOINTS.repositories.analyze(repositoryId), body);
}

/**
 * `GET /repositories/{id}/analysis` — the latest indexed snapshot.
 *
 * A {@link RepositoryVersion}: the commit, its `status`, and the file / symbol /
 * relationship counts. **404 when the repository has never been indexed**, which is a
 * legitimate first-run state rather than an error — render the "not indexed yet" empty
 * state instead of an error state.
 */
export async function latestAnalysis(repositoryId: UUID): Promise<RepositoryVersion> {
  return get<RepositoryVersion>(ENDPOINTS.repositories.analysis(repositoryId));
}

/**
 * `GET /repositories/{id}/jobs` — job history, newest first.
 *
 * Covers both job types, failures included, so this is the repository's audit trail.
 * Filter with `status` and `job_type`.
 */
export async function jobs(
  repositoryId: UUID,
  params?: JobListParams,
): Promise<Page<Job>> {
  return get<Page<Job>>(ENDPOINTS.repositories.jobs(repositoryId), { params });
}

/**
 * `GET /jobs/{id}` — one job's status, stage, progress and timings.
 *
 * The polling fallback when the SSE stream is unavailable or has reported an error.
 */
export async function job(jobId: UUID): Promise<Job> {
  return get<Job>(ENDPOINTS.jobs.detail(jobId));
}

/**
 * `POST /jobs/{id}/retry` — send a failed or wedged job back to the queue.
 *
 * Accepted for a job that failed, was cancelled, was dead-lettered, is still `queued`
 * with no worker, or is wedged behind an expired lock. The job keeps its id, so a stream
 * or poll already following it picks the new run up.
 *
 * 409 has two meanings worth distinguishing in the UI: `job_already_completed` (re-run the
 * commit with `analyzeRepository(id, { force: true })` instead) and `job_in_progress` (a
 * worker really is on it).
 */
export async function retryJob(jobId: UUID): Promise<Job> {
  return post<Job>(ENDPOINTS.jobs.retry(jobId));
}

/**
 * `POST /jobs/{id}/cancel` — stop a queued or running job.
 *
 * The job moves to `cancelled` immediately; the Celery revoke that follows is best
 * effort. A worker already inside the analysis is asked to stop rather than killed, so
 * it may run for another moment before it notices — the row is terminal either way, and
 * that is what the poll, the stream and the reaper all read.
 *
 * 409 `job_already_terminal` means it finished before the click landed.
 */
export async function cancelJob(jobId: UUID): Promise<Job> {
  return post<Job>(ENDPOINTS.jobs.cancel(jobId));
}
