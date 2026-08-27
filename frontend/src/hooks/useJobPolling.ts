/**
 * Following one analysis job to its end.
 *
 * Analysis is never awaited over HTTP: `POST …/analyze` answers 202 with a {@link Job} and
 * the work happens in a worker. This module is the single place that turns that job id into
 * live progress, and it is the only place in the frontend that touches the SSE stream.
 *
 * ## Two transports, one observable behaviour
 *
 * 1. **Stream (preferred).** `subscribeToJob` opens `GET /jobs/{id}/events`, which pushes a
 *    snapshot on connect, a frame per stage, and exactly one terminal frame before closing.
 *    Nothing is polled while it is healthy.
 * 2. **Polling (fallback).** The stream reports a failure through `onError` — a hostile
 *    proxy buffering `text/event-stream`, a dropped connection, 75s of silence, a browser
 *    with neither streaming `fetch` nor `EventSource`. That is *never* a completion: the job
 *    is almost certainly still running, so this hook switches to re-reading
 *    `GET /jobs/{id}` every {@link POLL_INTERVAL_MS} until the job is terminal.
 *
 * Polling gives up after {@link POLL_TIMEOUT_MS} so a wedged `queued` job cannot poll
 * forever (`hasTimedOut`). A *healthy* stream is never timed out — a long `ai_reasoning`
 * stage heartbeats, and `subscribeToJob` already fails a stream that goes silent.
 *
 * ## Stopping
 *
 * Both transports stop the moment `status` is `completed`, `failed`, `cancelled` or
 * `dead_letter` (`isTerminalJobStatus`). On the way out the job's parents are invalidated —
 * the repository and everything derived from its index, the PR and its list pages — so the
 * UI refreshes itself without the page knowing a job existed.
 *
 * @example
 * const { job, stage, progress, isTerminal, error } = useJobPolling(jobId, {
 *   repositoryId,
 *   onTerminal: (status) => { if (status === "completed") setPanelOpen(false); },
 * });
 */

import * as React from "react";
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { analysis, subscribeToJob } from "@/api";
import type { ApiRequestError } from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import { toast } from "@/components/ui/toast";
import {
  isTerminalJobStatus,
  jobStageIndex,
  JOB_STAGES,
  JOB_STATUS_LABELS,
  POLL_INTERVAL_MS,
  POLL_TIMEOUT_MS,
} from "@/lib/constants";
import type { Job, JobEvent, JobStatus, JobStreamError, UUID } from "@/types";

/* ========================================================================== */
/* Types                                                                      */
/* ========================================================================== */

/** Which transport the hook is currently using. */
export type JobTransport =
  /** Not following anything: no id, disabled, or the job was already finished. */
  | "idle"
  /** An SSE subscription is open and has not reported a failure. */
  | "stream"
  /** The stream was unavailable or broke; `GET /jobs/{id}` is being re-read on a timer. */
  | "polling";

/**
 * The current pipeline stage, resolved once so no consumer re-derives it.
 *
 * The job's non-terminal *statuses* double as stage markers (`cloning`, `parsing`,
 * `graph_building`, …), which is why `index` is a position in `JOB_STAGES` rather than
 * something separate.
 */
export interface JobStageState {
  /** The job status this stage was derived from. */
  status: JobStatus;
  /** Canonical label, e.g. `"Graph building"`. Never empty. */
  label: string;
  /** One-line explanation of what the worker is doing, or `""` for terminal states. */
  description: string;
  /**
   * The worker's free-form `job.stage` string when it says something the status does not
   * (a sub-step such as a file name). `null` when it merely repeats the status.
   */
  detail: string | null;
  /** Zero-based position in `JOB_STAGES`; `-1` for `failed` / `cancelled` / `dead_letter`. */
  index: number;
  /** `JOB_STAGES.length` — the denominator for "step 5 of 11". */
  total: number;
}

/** Options for {@link useJobPolling}. */
export interface UseJobPollingOptions {
  /** Hold everything back even when `jobId` is present. */
  enabled?: boolean;
  /**
   * Owning repository, when the caller knows it.
   *
   * Used only to invalidate the right keys on completion. Without it the hook falls back to
   * `job.repository_id`, which is unavailable in the rare case where the job finishes before
   * the first `GET /jobs/{id}` has landed.
   */
  repositoryId?: UUID;
  /** Owning pull request, when the caller knows it. Same reasoning as `repositoryId`. */
  pullRequestId?: UUID;
  /** Fallback poll cadence in ms. Defaults to {@link POLL_INTERVAL_MS}. */
  pollIntervalMs?: number;
  /** Give up polling after this long in ms. Defaults to {@link POLL_TIMEOUT_MS}. */
  pollTimeoutMs?: number;
  /**
   * Never open the stream; poll from the start.
   *
   * For tests, and for a deployment behind a proxy known to buffer SSE.
   */
  disableStream?: boolean;
  /** Runs once when the job reaches a terminal status, after the cache is invalidated. */
  onTerminal?: (status: JobStatus) => void;
}

/** What {@link useJobPolling} returns. */
export interface UseJobPollingResult {
  /** The full job, or `undefined` until the first read lands. */
  job: Job | undefined;
  /** Resolved stage, or `null` while nothing is known yet. */
  stage: JobStageState | null;
  /** `0..100`, clamped. `0` while unknown — pair it with `stage.index` for a step counter. */
  progress: number;
  /** The job will not progress again: `completed`, `failed`, `cancelled`, `dead_letter`. */
  isTerminal: boolean;
  /**
   * Something the user must be told: the job could not be read, or the job itself failed.
   *
   * **Not** a stream failure — that is a transport detail the fallback already handled, and
   * is reported separately as {@link UseJobPollingResult.streamError}.
   */
  error: Error | null;
  /** Effective status, from whichever transport is freshest. */
  status: JobStatus | undefined;
  /** Which transport is in use right now. */
  transport: JobTransport;
  /**
   * The last stream failure, if any. Live updates degraded to polling — worth a quiet
   * "live updates unavailable" hint, never an error state.
   */
  streamError: JobStreamError | null;
  /** Polling hit {@link UseJobPollingOptions.pollTimeoutMs} and stopped. Offer a refresh. */
  hasTimedOut: boolean;
  /** No job data yet and a read is in flight. */
  isLoading: boolean;
  /** A read is in flight (including a poll tick over existing data). */
  isFetching: boolean;
  /** Re-read `GET /jobs/{id}` now. Also the escape hatch after `hasTimedOut`. */
  refetch: () => void;
}

/* ========================================================================== */
/* Helpers                                                                    */
/* ========================================================================== */

/** Stands in for an id that is not known yet; never fetched (see `useRepositories.ts`). */
const ABSENT_ID = "" as UUID;

function hasId(id: UUID | undefined | null): id is UUID {
  return typeof id === "string" && id !== "";
}

/** Clamp a reported progress value into `0..100`. */
function clampProgress(value: number | null | undefined): number {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return 0;
  }
  return Math.min(100, Math.max(0, value));
}

/** Resolve a status (plus the worker's free-form `stage`) into a {@link JobStageState}. */
function resolveStage(status: JobStatus, rawStage: string | null | undefined): JobStageState {
  const index = jobStageIndex(status);
  const descriptor = index >= 0 ? JOB_STAGES[index] : undefined;
  const trimmed = typeof rawStage === "string" ? rawStage.trim() : "";

  return {
    status,
    // The canonical label wins: `job.stage` is worker-supplied text, and a pipeline whose
    // step names drift with the backend's logging would be a poor progress indicator.
    label: descriptor?.label ?? JOB_STATUS_LABELS[status],
    description: descriptor?.description ?? "",
    detail: trimmed !== "" && trimmed !== status ? trimmed : null,
    index,
    total: JOB_STAGES.length,
  };
}

/**
 * Invalidate everything a finished job changed.
 *
 * Exported because a mutation that *starts* a job (`useAnalyzeRepository`) and a view that
 * *observes* one finishing need the same fan-out, and getting it wrong shows up as "the UI
 * is stale sometimes".
 *
 * @param queryClient The active client.
 * @param job The job, when it is in the cache.
 * @param fallback Ids the caller knows, used when `job` is unavailable.
 */
export function invalidateJobTargets(
  queryClient: QueryClient,
  job: Job | undefined,
  fallback: { repositoryId?: UUID; pullRequestId?: UUID } = {},
): void {
  const repositoryId = job?.repository_id ?? fallback.repositoryId;
  const pullRequestId = job?.pull_request_id ?? fallback.pullRequestId ?? undefined;

  if (repositoryId !== undefined && repositoryId !== "") {
    // The repository detail key is the prefix for health, hotspots, graph, dependencies,
    // symbols, files and the latest analysis — every one of which a new index changes.
    void queryClient.invalidateQueries({ queryKey: queryKeys.repositories.detail(repositoryId) });
    void queryClient.invalidateQueries({ queryKey: queryKeys.repositories.lists() });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.jobs.listsForRepository(repositoryId),
    });
    void queryClient.invalidateQueries({
      queryKey: queryKeys.pullRequests.listsForRepository(repositoryId),
    });
    // Every blast radius was computed against the previous index.
    void queryClient.invalidateQueries({ queryKey: queryKeys.impact.repository(repositoryId) });
    // Search results are cheap to drop wholesale, and `queryKeys.search.repository(id)` is
    // not a matching prefix of the keyword/semantic keys, so the root is what works here.
    void queryClient.invalidateQueries({ queryKey: queryKeys.search.all });
  }

  if (pullRequestId !== undefined && pullRequestId !== null && pullRequestId !== "") {
    // Prefix for the PR detail, its risk and its findings.
    void queryClient.invalidateQueries({ queryKey: queryKeys.pullRequests.detail(pullRequestId) });
  }
}

/* ========================================================================== */
/* One job, no streaming                                                      */
/* ========================================================================== */

/**
 * `GET /jobs/{id}` — one job, read once.
 *
 * For a row in a job-history table. To *follow* a running job use {@link useJobPolling},
 * which streams and falls back to polling.
 */
export function useJob(
  jobId: UUID | undefined,
  options: { enabled?: boolean } = {},
): UseQueryResult<Job, ApiRequestError> {
  const id = jobId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.jobs.detail(id),
    queryFn: () => analysis.job(id),
    enabled: hasId(jobId) && (options.enabled ?? true),
  });
}

/* ========================================================================== */
/* The live one                                                               */
/* ========================================================================== */

/**
 * Follow a job to its terminal status: stream first, poll if the stream is unavailable.
 *
 * @param jobId The job to follow. `undefined` is legal and follows nothing.
 * @param options See {@link UseJobPollingOptions}.
 */
export function useJobPolling(
  jobId: UUID | undefined,
  options: UseJobPollingOptions = {},
): UseJobPollingResult {
  const {
    enabled: enabledOption = true,
    repositoryId,
    pullRequestId,
    pollIntervalMs = POLL_INTERVAL_MS,
    pollTimeoutMs = POLL_TIMEOUT_MS,
    disableStream = false,
    onTerminal,
  } = options;

  const queryClient = useQueryClient();
  const id = jobId ?? ABSENT_ID;
  const enabled = hasId(jobId) && enabledOption;

  const [transport, setTransport] = React.useState<JobTransport>("idle");
  const [liveEvent, setLiveEvent] = React.useState<JobEvent | null>(null);
  const [streamError, setStreamError] = React.useState<JobStreamError | null>(null);
  const [hasTimedOut, setHasTimedOut] = React.useState(false);

  /** When the polling fallback started, so the give-up clock is not the mount clock. */
  const pollingSinceRef = React.useRef<number | null>(null);

  // Latest-callback refs: the subscription effect must not re-run (and resubscribe) just
  // because a parent re-rendered with a new closure.
  const onTerminalRef = React.useRef<UseJobPollingOptions["onTerminal"]>(onTerminal);
  React.useEffect(() => {
    onTerminalRef.current = onTerminal;
  }, [onTerminal]);

  const fallbackIdsRef = React.useRef({ repositoryId, pullRequestId });
  React.useEffect(() => {
    fallbackIdsRef.current = { repositoryId, pullRequestId };
  }, [repositoryId, pullRequestId]);

  // Following a different job is a different subject: drop the previous job's live state
  // during render rather than in an effect, so no frame ever shows job B with job A's
  // progress. This is React's supported "adjust state when a prop changes" pattern.
  const previousIdRef = React.useRef<UUID>(id);
  if (previousIdRef.current !== id) {
    previousIdRef.current = id;
    pollingSinceRef.current = null;
    setTransport("idle");
    setLiveEvent(null);
    setStreamError(null);
    setHasTimedOut(false);
  }

  /* ---------------------------------------------------------------------- */
  /* The read                                                               */
  /* ---------------------------------------------------------------------- */

  const query = useQuery({
    queryKey: queryKeys.jobs.detail(id),
    queryFn: () => analysis.job(id),
    enabled,
    // A running job's state is the one thing in this app that genuinely changes per second,
    // so the client-wide 30s window would defeat the fallback entirely.
    staleTime: 0,
    // Function form: the decision is made against the freshest page in the cache rather
    // than a value captured when this options object was built.
    refetchInterval: (activeQuery) => {
      const status = activeQuery.state.data?.status;
      if (status !== undefined && isTerminalJobStatus(status)) {
        return false;
      }
      if (hasTimedOut || transport !== "polling") {
        return false;
      }
      return pollIntervalMs;
    },
  });

  /**
   * The job is known to be finished.
   *
   * Read straight off the query rather than out of the cache, so it also becomes true the
   * moment a stream event merges a terminal status in.
   */
  const knownTerminal = query.data !== undefined && isTerminalJobStatus(query.data.status);

  /* ---------------------------------------------------------------------- */
  /* The stream                                                             */
  /* ---------------------------------------------------------------------- */

  // `knownTerminal` is a dependency on purpose. On a cold mount the cache is empty, so the
  // subscription opens before anything is known about the job — which is right for a running
  // one, since the stream's connect snapshot is the fastest path to first progress. The
  // moment the read comes back terminal this effect re-runs, its cleanup closes the stream,
  // and the transport settles to `idle`; waiting for the read first would instead delay live
  // progress for every job that really is in flight.
  React.useEffect(() => {
    if (!enabled || knownTerminal) {
      setTransport("idle");
      return;
    }

    const jobKey = queryKeys.jobs.detail(id);

    /**
     * A terminal frame is not a full {@link Job} — it carries status, stage and progress but
     * not `completed_at`, `duration_ms` or `error` — so the row itself is re-read.
     *
     * Invalidating the *parents* is deliberately not done here: that has to happen for the
     * polling path too, so it lives in the transport-independent effect below.
     */
    const settle = (): void => {
      void queryClient.invalidateQueries({ queryKey: jobKey, exact: true });
    };

    if (disableStream) {
      pollingSinceRef.current = Date.now();
      setTransport("polling");
      return;
    }

    setTransport("stream");
    setStreamError(null);

    return subscribeToJob(id, {
      onEvent: (event) => {
        setLiveEvent(event);
        // Also merge into the cache so sibling consumers of this job (a header badge, a
        // jobs table) move in step. Only when there is something to merge into: a Job
        // cannot be synthesised from a JobEvent, which carries no `job_type` or
        // `commit_sha`, and `liveEvent` above already covers this hook.
        queryClient.setQueryData<Job>(jobKey, (previous) =>
          previous === undefined
            ? previous
            : {
                ...previous,
                status: event.status,
                stage: event.stage ?? previous.stage,
                progress: event.progress ?? previous.progress,
              },
        );
      },
      onCompleted: settle,
      onFailed: settle,
      onCancelled: settle,
      onError: (failure) => {
        // Never a completion. The job is almost certainly still running, so degrade to
        // polling rather than reporting anything to the user.
        setStreamError(failure);
        pollingSinceRef.current = Date.now();
        setTransport("polling");
      },
    });
  }, [enabled, knownTerminal, id, disableStream, queryClient]);

  /* ---------------------------------------------------------------------- */
  /* Derived state                                                          */
  /* ---------------------------------------------------------------------- */

  const job = query.data;
  const queryStatus = job?.status;
  const queryIsTerminal = queryStatus !== undefined && isTerminalJobStatus(queryStatus);

  // Once the API reports a terminal status it wins outright. A stream that died mid-run can
  // leave `liveEvent` stuck on an old stage, and "Parsing" on a finished job is worse than
  // no live value at all. Below terminal, the stream is the fresher of the two.
  const liveSource = queryIsTerminal ? null : liveEvent;

  const status: JobStatus | undefined = liveSource?.status ?? queryStatus;
  const rawStage = liveSource?.stage ?? job?.stage ?? null;
  const progress = clampProgress(liveSource?.progress ?? job?.progress);
  const isTerminal = status !== undefined && isTerminalJobStatus(status);

  /* ---------------------------------------------------------------------- */
  /* Settling, whichever transport got there                                */
  /* ---------------------------------------------------------------------- */

  /** The job this hook has seen *running*, so a finished job is not re-settled on mount. */
  const observedRunningRef = React.useRef<UUID | null>(null);
  React.useEffect(() => {
    if (status !== undefined && !isTerminalJobStatus(status)) {
      observedRunningRef.current = id;
    }
  }, [status, id]);

  /** `"{jobId}:{status}"` of the transition already acted on, so it fires exactly once. */
  const settledRef = React.useRef<string | null>(null);
  React.useEffect(() => {
    if (!enabled || status === undefined || !isTerminalJobStatus(status)) {
      return;
    }
    // Only a transition we watched happen. Mounting a panel on a job that finished last
    // week must not invalidate (and therefore refetch) the whole repository tree.
    if (observedRunningRef.current !== id) {
      return;
    }
    const marker = `${id}:${status}`;
    if (settledRef.current === marker) {
      return;
    }
    settledRef.current = marker;

    invalidateJobTargets(
      queryClient,
      queryClient.getQueryData<Job>(queryKeys.jobs.detail(id)),
      fallbackIdsRef.current,
    );
    onTerminalRef.current?.(status);
  }, [enabled, status, id, queryClient]);

  /* ---------------------------------------------------------------------- */
  /* The polling give-up clock                                              */
  /* ---------------------------------------------------------------------- */

  React.useEffect(() => {
    if (!enabled || isTerminal || transport !== "polling" || hasTimedOut) {
      return;
    }
    const since = pollingSinceRef.current ?? Date.now();
    const remaining = pollTimeoutMs - (Date.now() - since);
    if (remaining <= 0) {
      setHasTimedOut(true);
      return;
    }
    const timer = setTimeout(() => {
      setHasTimedOut(true);
    }, remaining);
    return () => {
      clearTimeout(timer);
    };
  }, [enabled, isTerminal, transport, hasTimedOut, pollTimeoutMs]);

  const stage = React.useMemo<JobStageState | null>(
    () => (status === undefined ? null : resolveStage(status, rawStage)),
    [status, rawStage],
  );

  const error = React.useMemo<Error | null>(() => {
    // A failed read comes first: without it we do not know the job's state at all.
    if (query.error !== null) {
      return query.error;
    }
    if (status === "failed" || status === "dead_letter") {
      return new Error(job?.error ?? "The analysis job failed.");
    }
    // `cancelled` is a deliberate act, not a failure — the view says so on its own.
    return null;
  }, [query.error, status, job?.error]);

  return {
    job,
    stage,
    progress,
    isTerminal,
    error,
    status,
    transport,
    streamError,
    hasTimedOut,
    isLoading: query.isLoading,
    isFetching: query.isFetching,
    refetch: () => {
      void query.refetch();
    },
  };
}

/* ========================================================================== */
/* Retry                                                                     */
/* ========================================================================== */

/** Variables for {@link useRetryJob}. */
export interface RetryJobVariables {
  jobId: UUID;
  /** Owning repository, when known — used to refresh its job history. */
  repositoryId?: UUID;
}

/** Per-call overrides accepted by {@link useRetryJob}. */
export interface JobMutationOptions<TData, TVariables> {
  /** Runs after the cache has been invalidated and the toast raised. */
  onSuccess?: (data: TData, variables: TVariables) => void;
  /** Replace the success toast text, or pass `null` to stay silent. */
  successMessage?: string | null;
}

/**
 * `POST /jobs/{id}/retry` — send a failed or wedged job back to the queue.
 *
 * Accepted for a job that failed, was cancelled, was dead-lettered, is still `queued` with
 * no worker, or is wedged behind an expired lock. **The job keeps its id**, so a
 * `useJobPolling` already mounted on it picks the new run up.
 *
 * Two 409s are worth telling apart in the UI, and the server's own message does:
 * `job_already_completed` (re-run the commit with `useAnalyzeRepository` and `force: true`
 * instead) and `job_in_progress` (a worker really is on it).
 */
/**
 * `POST /jobs/{id}/cancel` — stop a queued or running job.
 *
 * Before this existed the only "stop" was the poll timing out after fifteen minutes,
 * which told the user the job "may still be running" because it was, and a refresh
 * re-attached to it as though the analysis had restarted itself.
 *
 * The cancelled job keeps its id and stays visible, so the progress panel can show that
 * it was stopped deliberately rather than simply vanishing. `useRetryJob` accepts a
 * cancelled job, so stopping is not a dead end.
 */
export function useCancelJob(
  options: JobMutationOptions<Job, RetryJobVariables> = {},
): UseMutationResult<Job, ApiRequestError, RetryJobVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ jobId }: RetryJobVariables) => analysis.cancelJob(jobId),
    meta: { errorMessage: "Could not cancel the job." },
    onSuccess: (job, variables) => {
      queryClient.setQueryData(queryKeys.jobs.detail(job.id), job);
      const owningRepository = variables.repositoryId ?? job.repository_id;
      void queryClient.invalidateQueries({
        queryKey: queryKeys.jobs.listsForRepository(owningRepository),
      });

      const message = options.successMessage ?? "Analysis cancelled.";
      if (message !== null) {
        toast.success(message, { description: "You can run it again whenever you like." });
      }
      options.onSuccess?.(job, variables);
    },
  });
}

export function useRetryJob(
  options: JobMutationOptions<Job, RetryJobVariables> = {},
): UseMutationResult<Job, ApiRequestError, RetryJobVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ jobId }: RetryJobVariables) => analysis.retryJob(jobId),
    // No override: the server distinguishes `job_already_completed` from `job_in_progress`,
    // and that distinction is the whole value of the message.
    onSuccess: (job, variables) => {
      queryClient.setQueryData(queryKeys.jobs.detail(job.id), job);
      const owningRepository = variables.repositoryId ?? job.repository_id;
      void queryClient.invalidateQueries({
        queryKey: queryKeys.jobs.listsForRepository(owningRepository),
      });

      const message = options.successMessage ?? "Job re-queued.";
      if (message !== null) {
        toast.success(message, { description: "Progress resumes under the same job." });
      }
      options.onSuccess?.(job, variables);
    },
  });
}
