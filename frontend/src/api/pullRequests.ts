/**
 * Pull requests, risk and findings — `app/api/v1/pull_requests.py`.
 *
 * The dashboard's deep-investigation surface. The GitHub PR itself is the primary
 * interface, so these reads exist to answer "why did it score that?" — the risk
 * breakdown, the evidence behind each finding, the files and symbols the diff touched.
 *
 * One shape trap, mirrored from the API: `changed_files` is a **count** on the list model
 * ({@link PullRequest}) and the **list of files** on the detail model
 * ({@link PullRequestDetail}). Neither type extends the other, so TypeScript will not let
 * you confuse them — but do not assume a `.length`.
 */

import { get, post } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
import type {
  AnalyzeRequest,
  Finding,
  FindingListParams,
  Job,
  Page,
  PRAnalysis,
  PullRequest,
  PullRequestDetail,
  PullRequestListParams,
  UUID,
} from "@/types";

/**
 * `GET /repositories/{id}/pull-requests` — one page of pull requests, newest first.
 *
 * `risk_score`, `risk_level`, `analysis_status` and `findings_count` are denormalised from
 * the newest analysis, so a list view needs no second request per row. They stay
 * `null`/`0` while no analysis exists.
 */
/**
 * `POST /repositories/{id}/pull-requests/sync` — re-read open pull requests from GitHub.
 *
 * For when a webhook never arrived: a failed delivery, an App installed after the pull
 * request was already open, or a minute of downtime. Upserts on GitHub's numeric id so
 * nothing is duplicated, and deliberately queues no analyses.
 */
export async function sync(repositoryId: UUID): Promise<Page<PullRequest>> {
  return post<Page<PullRequest>>(ENDPOINTS.pullRequests.sync(repositoryId));
}

export async function list(
  repositoryId: UUID,
  params?: PullRequestListParams,
): Promise<Page<PullRequest>> {
  return get<Page<PullRequest>>(ENDPOINTS.repositories.pullRequests(repositoryId), {
    params,
  });
}

/**
 * `GET /pull-requests/{id}` — the PR page's whole payload.
 *
 * A {@link PullRequestDetail}: the pull request, its `latest_analysis`, the published
 * `findings`, and `changed_files` as {@link import("@/types").ChangedFile} objects with the
 * qualified names of the symbols each diff touched.
 */
export async function detail(pullRequestId: UUID): Promise<PullRequestDetail> {
  return get<PullRequestDetail>(ENDPOINTS.pullRequests.detail(pullRequestId));
}

/**
 * `POST /pull-requests/{id}/analyze` — (re-)analyse the head commit. Answers 202.
 *
 * Defaults to the PR's current head. `force: true` bypasses the idempotency check and
 * re-runs a commit that has already been analysed. Follow the returned job with
 * `subscribeToJob`.
 */
export async function analyze(
  pullRequestId: UUID,
  body?: AnalyzeRequest,
): Promise<Job> {
  return post<Job>(ENDPOINTS.pullRequests.analyze(pullRequestId), body);
}

/**
 * `GET /pull-requests/{id}/risk` — the newest analysis on its own.
 *
 * The explainable payload: `risk_breakdown` (six weighted `0..100` components, each with a
 * one-line rationale in `explanations`), the deterministic `signals` bundle the engine was
 * fed, `blast_radius`, and the LLM cost and token counts. 404 until an analysis has run.
 */
export async function risk(pullRequestId: UUID): Promise<PRAnalysis> {
  return get<PRAnalysis>(ENDPOINTS.pullRequests.risk(pullRequestId));
}

/**
 * `GET /pull-requests/{id}/findings` — the findings of the newest analysis.
 *
 * Filtered to `min_confidence >= 0.7` by default, matching the publishing gate that
 * decides what gets commented on the PR. **Pass `min_confidence: 0` to show what the gate
 * dropped** — that is the whole point of this surface existing separately from GitHub.
 * Omitting `status` returns every status, suppressed included.
 *
 * Sort with `sortFindings` from `@/lib/risk` rather than by hand; the server's order is
 * not severity-ranked.
 */
export async function findings(
  pullRequestId: UUID,
  params?: FindingListParams,
): Promise<Finding[]> {
  return get<Finding[]>(ENDPOINTS.pullRequests.findings(pullRequestId), { params });
}
