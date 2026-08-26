/**
 * Pull requests, their risk breakdown and their findings.
 *
 * The dashboard is the *secondary* surface — the GitHub PR is where a reviewer normally
 * reads the result — so these hooks exist to answer the question GitHub cannot: "why did
 * it score that, and what did the publishing gate drop?"
 *
 * Conventions are the ones documented at the top of `useRepositories.ts`: optional ids with
 * an `enabled` guard, mutation ids in the variables, errors toasted centrally by
 * `app/query-client.ts`.
 *
 * ## One shape trap, inherited from the API
 *
 * `changed_files` is a **count** on the list model ({@link PullRequest}) and the **list of
 * files** on the detail model ({@link PullRequestDetail}). Neither type extends the other,
 * so TypeScript catches the confusion — but do not reach for `.length` on a row.
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { pullRequests } from "@/api";
import type { ApiRequestError } from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import { toast } from "@/components/ui/toast";
import { POLL_INTERVAL_MS } from "@/lib/constants";
import { sortFindings } from "@/lib/risk";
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

/* ========================================================================== */
/* Shared option shapes                                                       */
/* ========================================================================== */

/** Per-call overrides accepted by every pull-request *query* hook. */
export interface PullRequestQueryOptions {
  /** Hold the request back even when the id is present. */
  enabled?: boolean;
  /** Override the client-wide 30s staleness window (ms). */
  staleTime?: number;
}

/** Per-call overrides accepted by every pull-request *mutation* hook. */
export interface PullRequestMutationOptions<TData, TVariables> {
  /** Runs after the cache has been invalidated and the toast raised. */
  onSuccess?: (data: TData, variables: TVariables) => void;
  /** Replace the success toast text, or pass `null` to stay silent. */
  successMessage?: string | null;
}

/** Stands in for an id that is not known yet; never fetched (see `useRepositories.ts`). */
const ABSENT_ID = "" as UUID;

function hasId(id: UUID | undefined | null): id is UUID {
  return typeof id === "string" && id !== "";
}

/**
 * Module-level so the `select` identity is stable across renders.
 *
 * The server's order is insertion order, not severity-ranked, and every findings surface
 * wants the same ranking — most severe, then most confident, then file and line. Doing it
 * in `select` means the sorted array is memoised by TanStack Query rather than recomputed
 * on every render of every consumer.
 */
const selectSortedFindings = (findings: Finding[]): Finding[] => sortFindings(findings);

/* ========================================================================== */
/* Reads                                                                      */
/* ========================================================================== */

/** Extra options for {@link usePullRequestList}. */
export interface PullRequestListOptions extends PullRequestQueryOptions {
  /**
   * Re-read the page every {@link POLL_INTERVAL_MS} while any row is still being analysed.
   *
   * `analysis_status` is denormalised onto the row, so a list can watch its own rows finish
   * without one job subscription per PR.
   */
  pollWhileAnalyzing?: boolean;
}

/**
 * `GET /repositories/{id}/pull-requests` — one page of pull requests, newest first.
 *
 * `risk_score`, `risk_level`, `analysis_status` and `findings_count` are denormalised from
 * the newest analysis, so a list view needs no second request per row. They stay `null`/`0`
 * while no analysis exists.
 */
export function usePullRequestList(
  repositoryId: UUID | undefined,
  params?: PullRequestListParams,
  options: PullRequestListOptions = {},
): UseQueryResult<Page<PullRequest>, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  const pollWhileAnalyzing = options.pollWhileAnalyzing ?? false;

  return useQuery({
    queryKey: queryKeys.pullRequests.list(id, params),
    queryFn: () => pullRequests.list(id, params),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
    refetchInterval: (query) => {
      if (!pollWhileAnalyzing) {
        return false;
      }
      const items = query.state.data?.items ?? [];
      const running = items.some(
        (pr) => pr.analysis_status === "pending" || pr.analysis_status === "running",
      );
      return running ? POLL_INTERVAL_MS : false;
    },
  });
}

/**
 * `GET /pull-requests/{id}` — the PR page's whole payload.
 *
 * Carries `latest_analysis`, the published `findings`, and `changed_files` as
 * {@link import("@/types").ChangedFile} objects naming the symbols each diff touched.
 */
export function usePullRequest(
  pullRequestId: UUID | undefined,
  options: PullRequestQueryOptions = {},
): UseQueryResult<PullRequestDetail, ApiRequestError> {
  const id = pullRequestId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.pullRequests.detail(id),
    queryFn: () => pullRequests.detail(id),
    enabled: hasId(pullRequestId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/**
 * `GET /pull-requests/{id}/risk` — the newest analysis, on its own.
 *
 * The explainable payload: `risk_breakdown` (six weighted `0..100` components, each with a
 * one-line rationale in `explanations`), the deterministic `signals` bundle the engine was
 * fed, `blast_radius`, and the LLM cost and token counts.
 *
 * **404 until an analysis has run**, which is a normal state — the toast is silenced and
 * retries are off, so check `error.isNotFound` and render "not analysed yet".
 */
export function usePullRequestRisk(
  pullRequestId: UUID | undefined,
  options: PullRequestQueryOptions = {},
): UseQueryResult<PRAnalysis, ApiRequestError> {
  const id = pullRequestId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.pullRequests.risk(id),
    queryFn: () => pullRequests.risk(id),
    enabled: hasId(pullRequestId) && (options.enabled ?? true),
    staleTime: options.staleTime,
    retry: false,
    meta: { silenceError: true },
  });
}

/**
 * `GET /pull-requests/{id}/findings` — the findings of the newest analysis.
 *
 * Already sorted the way the product ranks them (see {@link sortFindings}); do not sort
 * again at the call site.
 *
 * Filtered to `min_confidence >= 0.7` by default, matching the gate that decides what gets
 * commented on the PR. **Pass `min_confidence: 0` to show what the gate dropped** — that is
 * the reason this surface exists separately from GitHub. Omitting `status` returns every
 * status, suppressed included.
 */
export function usePullRequestFindings(
  pullRequestId: UUID | undefined,
  params?: FindingListParams,
  options: PullRequestQueryOptions = {},
): UseQueryResult<Finding[], ApiRequestError> {
  const id = pullRequestId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.pullRequests.findings(id, params),
    queryFn: () => pullRequests.findings(id, params),
    select: selectSortedFindings,
    enabled: hasId(pullRequestId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/* ========================================================================== */
/* Mutations                                                                  */
/* ========================================================================== */

/** Variables for {@link useAnalyzePullRequest}. */
export interface AnalyzePullRequestVariables {
  pullRequestId: UUID;
  /**
   * Owning repository, when the caller knows it. Used only to refresh that repository's
   * list pages; the analysis itself is identified by `pullRequestId` alone.
   */
  repositoryId?: UUID;
  /** Defaults to the PR's current head. `force: true` re-runs an analysed commit. */
  body?: AnalyzeRequest;
}

/**
 * `POST /pull-requests/{id}/analyze` — (re-)analyse the head commit. Answers 202.
 *
 * Nothing is awaited over HTTP: hand the returned `job.id` to `useJobPolling` to follow it.
 * `force: true` bypasses the idempotency check; without it, an already-analysed commit
 * returns its existing job.
 */
export function useAnalyzePullRequest(
  options: PullRequestMutationOptions<Job, AnalyzePullRequestVariables> = {},
): UseMutationResult<Job, ApiRequestError, AnalyzePullRequestVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ pullRequestId, body }: AnalyzePullRequestVariables) =>
      pullRequests.analyze(pullRequestId, body),
    meta: { errorMessage: "Could not queue the analysis." },
    onSuccess: (job, variables) => {
      // Seed the job cache so `useJobPolling(job.id)` renders a stage before its first fetch.
      queryClient.setQueryData(queryKeys.jobs.detail(job.id), job);

      // `analysis_status` is denormalised onto both the row and the detail payload, so both
      // are stale the moment the job is queued.
      void queryClient.invalidateQueries({
        queryKey: queryKeys.pullRequests.detail(variables.pullRequestId),
      });
      const repositoryId = variables.repositoryId ?? job.repository_id;
      void queryClient.invalidateQueries({
        queryKey: queryKeys.pullRequests.listsForRepository(repositoryId),
      });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.jobs.listsForRepository(repositoryId),
      });

      const message = options.successMessage ?? "Analysis queued.";
      if (message !== null) {
        toast.success(message, { description: "Progress appears as the worker picks it up." });
      }
      options.onSuccess?.(job, variables);
    },
  });
}
