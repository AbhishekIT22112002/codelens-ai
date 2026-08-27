/**
 * Repository reads and writes, plus the GitHub-installation calls the connect flow needs.
 *
 * Every hook in this layer exists so a feature component never touches `@/api` directly:
 * the query key, the `enabled` guard, the staleness window and the post-mutation
 * invalidation all live here, once, next to each other. Two components asking for the same
 * repository therefore share one request and one cache entry, and a completed index job
 * refreshes both.
 *
 * ## Conventions used by every hook file in `hooks/`
 *
 * - **Ids are optional parameters with an `enabled` guard.** `useRepository(undefined)` is
 *   legal and simply does not fetch, so a component can call it before the router has
 *   resolved `:repoId` without a conditional hook call (which React forbids).
 * - **Mutation ids travel in the mutation variables, never in the hook argument.**
 *   `useDeleteRepository().mutate({ repositoryId })`. One calling convention everywhere,
 *   and the same hook instance works from a list row, a dialog and a detail header.
 * - **Errors are not handled here.** `app/query-client.ts` turns every rejection into a
 *   toast from its `QueryCache`/`MutationCache` handlers. Pass `meta.errorMessage` to
 *   improve the wording, or `meta.silenceError` when the view renders the failure itself.
 * - **Success toasts are raised here**, because only the mutation knows what succeeded.
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { analysis, github, repositories } from "@/api";
import type { ApiRequestError } from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import { toast } from "@/components/ui/toast";
import { isTerminalJobStatus, POLL_INTERVAL_MS } from "@/lib/constants";
import type {
  AnalyzeRequest,
  GitHubRepositorySummary,
  Hotspot,
  HotspotParams,
  InstallUrlResponse,
  Installation,
  InstallationListParams,
  Job,
  JobListParams,
  Page,
  Repository,
  RepositoryCreate,
  RepositoryDetail,
  RepositoryHealth,
  RepositoryListParams,
  RepositoryUpdate,
  RepositoryVersion,
  UUID,
} from "@/types";

/* ========================================================================== */
/* Shared option shapes                                                       */
/* ========================================================================== */

/** Per-call overrides accepted by every repository *query* hook. */
export interface RepositoryQueryOptions {
  /**
   * Hold the request back even when the id is present — a collapsed panel, an
   * unselected tab. Combined with the id guard, never with `||`.
   */
  enabled?: boolean;
  /** Override the client-wide 30s staleness window (ms). */
  staleTime?: number;
}

/** Per-call overrides accepted by every repository *mutation* hook. */
export interface RepositoryMutationOptions<TData, TVariables> {
  /** Runs after the cache has been invalidated and the toast raised. */
  onSuccess?: (data: TData, variables: TVariables) => void;
  /** Replace the success toast text, or pass `null` to stay silent. */
  successMessage?: string | null;
}

/**
 * An id that may not be known yet.
 *
 * The empty string stands in for "absent" inside the query key. Nothing is ever fetched or
 * written under it because `enabled` is false whenever the real id is missing, so the
 * placeholder entry stays empty forever.
 */
const ABSENT_ID = "" as UUID;

/** Whether an optional id is usable as a request parameter. */
function hasId(id: UUID | undefined | null): id is UUID {
  return typeof id === "string" && id !== "";
}

/* ========================================================================== */
/* Repository reads                                                           */
/* ========================================================================== */

/**
 * `GET /repositories` — one page of connected repositories.
 *
 * `page` is 1-based; the server caps `page_size` at 100. Disconnected repositories are
 * hidden unless `include_inactive` is set.
 */
export function useRepositoryList(
  params?: RepositoryListParams,
  options: RepositoryQueryOptions = {},
): UseQueryResult<Page<Repository>, ApiRequestError> {
  return useQuery({
    queryKey: queryKeys.repositories.list(params),
    queryFn: () => repositories.list(params),
    enabled: options.enabled ?? true,
    staleTime: options.staleTime,
  });
}

/**
 * `GET /repositories/{id}` — the repository page's whole payload.
 *
 * Carries `latest_version`, `stats`, `open_pr_count` and `last_analysis`, so an overview
 * needs no second round trip.
 */
export function useRepository(
  repositoryId: UUID | undefined,
  options: RepositoryQueryOptions = {},
): UseQueryResult<RepositoryDetail, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.detail(id),
    queryFn: () => repositories.detail(id),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/**
 * `GET /repositories/{id}/health` — the health scorecard.
 *
 * Higher is better for `health_score`, `security_score` and `test_score`; worse for
 * `risk_score` and `complexity_score`. Also carries `high_risk_modules` and the `trend`
 * series.
 */
export function useRepositoryHealth(
  repositoryId: UUID | undefined,
  options: RepositoryQueryOptions = {},
): UseQueryResult<RepositoryHealth, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.health(id),
    queryFn: () => repositories.health(id),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/**
 * `GET /repositories/{id}/hotspots` — files combining complexity, churn and centrality.
 *
 * Ranked by `hotspot_score` descending. `limit` is `1..200` (default 20).
 */
export function useHotspots(
  repositoryId: UUID | undefined,
  params?: HotspotParams,
  options: RepositoryQueryOptions = {},
): UseQueryResult<Hotspot[], ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.hotspots(id, params),
    queryFn: () => repositories.hotspots(id, params),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/**
 * `GET /repositories/{id}/analysis` — the latest indexed snapshot.
 *
 * **A 404 here is the first-run state, not a failure**: it means the repository has never
 * been indexed. The error toast is therefore silenced and retries are off — read
 * `isError` together with `error.isNotFound` and render the "not indexed yet" empty state
 * with an *Analyze* action.
 */
export function useLatestAnalysis(
  repositoryId: UUID | undefined,
  options: RepositoryQueryOptions = {},
): UseQueryResult<RepositoryVersion, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.analysis(id),
    queryFn: () => analysis.latestAnalysis(id),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
    retry: false,
    meta: { silenceError: true },
  });
}

/** Extra options for {@link useRepositoryJobs}. */
export interface RepositoryJobsOptions extends RepositoryQueryOptions {
  /**
   * Re-read the page every {@link POLL_INTERVAL_MS} while any job on it is non-terminal.
   *
   * For a job *table*. To follow one job's progress use `useJobPolling`, which streams over
   * SSE and only polls when the stream is unavailable.
   */
  pollWhileActive?: boolean;
}

/**
 * `GET /repositories/{id}/jobs` — job history, newest first.
 *
 * Covers both job types and includes failures, so this is the repository's audit trail.
 */
export function useRepositoryJobs(
  repositoryId: UUID | undefined,
  params?: JobListParams,
  options: RepositoryJobsOptions = {},
): UseQueryResult<Page<Job>, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  const pollWhileActive = options.pollWhileActive ?? false;

  return useQuery({
    queryKey: queryKeys.jobs.list(id, params),
    queryFn: () => analysis.jobs(id, params),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
    // Function form so the decision is made against the freshest page rather than a
    // value captured when the options object was built.
    refetchInterval: (query) => {
      if (!pollWhileActive) {
        return false;
      }
      const items = query.state.data?.items ?? [];
      const active = items.some((job) => !isTerminalJobStatus(job.status));
      return active ? POLL_INTERVAL_MS : false;
    },
  });
}

/* ========================================================================== */
/* GitHub installations (the connect flow)                                    */
/* ========================================================================== */

/**
 * `GET /github/installations` — the App installations linked to this organization.
 *
 * `suspended_at` and `deleted_at` are the states worth surfacing: a suspended installation
 * stops delivering webhooks, and a deleted one only appears with `include_deleted`.
 */
export function useInstallations(
  params?: InstallationListParams,
  options: RepositoryQueryOptions = {},
): UseQueryResult<Installation[], ApiRequestError> {
  return useQuery({
    queryKey: queryKeys.github.installations(params),
    queryFn: () => github.installations(params),
    enabled: options.enabled ?? true,
    staleTime: options.staleTime,
  });
}

/**
 * `GET /github/install` — where to send the browser to install the GitHub App.
 *
 * A 503 means the deployment is running without GitHub credentials, which is a supported
 * configuration — so the toast is silenced and the caller should hide the connect button
 * rather than show an error.
 *
 * @param redirectTo Dashboard path to land on afterwards, e.g. `"/repositories"`.
 */
export function useInstallUrl(
  redirectTo?: string,
  options: RepositoryQueryOptions = {},
): UseQueryResult<InstallUrlResponse, ApiRequestError> {
  return useQuery({
    queryKey: queryKeys.github.installUrl(redirectTo),
    queryFn: () => github.installUrl(redirectTo),
    enabled: options.enabled ?? true,
    staleTime: options.staleTime,
    retry: false,
    meta: { silenceError: true },
  });
}

/* ========================================================================== */
/* Mutations                                                                  */
/* ========================================================================== */

/**
 * `GET /github/installations/{id}/available` — repositories the installation can see.
 *
 * Distinct from `useRepositoryList` filtered by installation, which only ever shows what
 * CodeLens has already imported. This is the other side: everything on GitHub, with
 * `is_connected` marking what is already tracked, so the connect screen can offer to
 * import the rest.
 *
 * Read-only. Listing does not connect anything.
 */
export function useAvailableRepositories(
  installationId: UUID | undefined,
  options: { enabled?: boolean } = {},
): UseQueryResult<GitHubRepositorySummary[], ApiRequestError> {
  return useQuery({
    queryKey: [...queryKeys.github.installations(), installationId, "available"] as const,
    queryFn: () => github.availableRepositories(installationId as UUID),
    enabled: (options.enabled ?? true) && installationId !== undefined,
    // The set of repositories an App can see changes rarely, and re-reading it costs a
    // GitHub round trip on every dialog open.
    staleTime: 60_000,
  });
}

/** Variables for {@link useConnectRepository}. */
export type ConnectRepositoryVariables = RepositoryCreate;

/**
 * `POST /repositories` — connect a repository.
 *
 * Supply exactly one of `full_name` (through an installation) or `clone_url` (a public
 * repository). Connecting indexes nothing: follow up with {@link useAnalyzeRepository}.
 *
 * 409 means it is already connected; 404 that GitHub does not expose it to the
 * installation.
 */
export function useConnectRepository(
  options: RepositoryMutationOptions<Repository, ConnectRepositoryVariables> = {},
): UseMutationResult<Repository, ApiRequestError, ConnectRepositoryVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (variables: ConnectRepositoryVariables) => repositories.create(variables),
    // No `errorMessage` override: the server's 409 / 404 wording ("already connected",
    // "not visible to this installation") is more specific than anything generic here.
    onSuccess: (repository, variables) => {
      // Only the list pages change: nothing is cached for a repository that did not
      // exist a moment ago.
      void queryClient.invalidateQueries({ queryKey: queryKeys.repositories.lists() });
      queryClient.setQueryData(queryKeys.repositories.detail(repository.id), repository);

      const message = options.successMessage ?? `Connected ${repository.full_name}.`;
      if (message !== null) {
        toast.success(message, { description: "Run an analysis to index it." });
      }
      options.onSuccess?.(repository, variables);
    },
  });
}

/** Variables for {@link useUpdateRepository}. */
export interface UpdateRepositoryVariables {
  repositoryId: UUID;
  body: RepositoryUpdate;
}

/**
 * `PATCH /repositories/{id}` — change settings.
 *
 * Send only the keys you are changing: an omitted key is left untouched, while an explicit
 * `null` clears the column. Requires an admin or owner (403 otherwise).
 */
export function useUpdateRepository(
  options: RepositoryMutationOptions<Repository, UpdateRepositoryVariables> = {},
): UseMutationResult<Repository, ApiRequestError, UpdateRepositoryVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ repositoryId, body }: UpdateRepositoryVariables) =>
      repositories.update(repositoryId, body),
    meta: { errorMessage: "Could not save the repository settings." },
    onSuccess: (repository, variables) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.repositories.lists() });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.repositories.detail(variables.repositoryId),
        // Settings do not change the index, so leave the graph, files and symbols alone.
        exact: true,
      });

      const message = options.successMessage ?? "Settings saved.";
      if (message !== null) {
        toast.success(message);
      }
      options.onSuccess?.(repository, variables);
    },
  });
}

/** Variables for {@link useDeleteRepository}. */
export interface DeleteRepositoryVariables {
  repositoryId: UUID;
  /** Shown in the toast, since the row is gone by the time it appears. */
  fullName?: string;
}

/**
 * `DELETE /repositories/{id}` — disconnect.
 *
 * Answers 204. Requires an admin or owner. Everything derived from the repository is
 * dropped from the cache rather than invalidated: refetching a deleted id would only 404.
 */
export function useDeleteRepository(
  options: RepositoryMutationOptions<void, DeleteRepositoryVariables> = {},
): UseMutationResult<void, ApiRequestError, DeleteRepositoryVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ repositoryId }: DeleteRepositoryVariables) => repositories.remove(repositoryId),
    meta: { errorMessage: "Could not disconnect the repository." },
    onSuccess: (_data, variables) => {
      queryClient.removeQueries({
        queryKey: queryKeys.repositories.detail(variables.repositoryId),
      });
      queryClient.removeQueries({
        queryKey: queryKeys.pullRequests.listsForRepository(variables.repositoryId),
      });
      queryClient.removeQueries({
        queryKey: queryKeys.jobs.listsForRepository(variables.repositoryId),
      });
      queryClient.removeQueries({ queryKey: queryKeys.impact.repository(variables.repositoryId) });
      // `queryKeys.search.repository(id)` is `["search", id]`, which is not a matching prefix
      // of the keyword (`["search","keyword",id,…]`) or semantic keys, so the root is what
      // actually clears them. Search results are cheap to drop wholesale.
      queryClient.removeQueries({ queryKey: queryKeys.search.all });
      queryClient.removeQueries({
        queryKey: queryKeys.conversations.listsForRepository(variables.repositoryId),
      });
      void queryClient.invalidateQueries({ queryKey: queryKeys.repositories.lists() });

      const name = variables.fullName ?? "Repository";
      const message = options.successMessage ?? `Disconnected ${name}.`;
      if (message !== null) {
        toast.success(message);
      }
      options.onSuccess?.(undefined, variables);
    },
  });
}

/** Variables for {@link useAnalyzeRepository}. */
export interface AnalyzeRepositoryVariables {
  repositoryId: UUID;
  /** Pin a commit with `sha`, resolve a branch/tag with `ref`, or omit for the default. */
  body?: AnalyzeRequest;
}

/**
 * `POST /repositories/{id}/analyze` — index a commit. Answers 202 with the {@link Job}.
 *
 * Nothing is awaited: hand the returned `job.id` to `useJobPolling` to follow it. Without
 * `force` the call is idempotent — an already-indexed commit returns its existing job
 * instead of doing the work twice. 409 means an analysis of the same commit is in flight.
 */
export function useAnalyzeRepository(
  options: RepositoryMutationOptions<Job, AnalyzeRepositoryVariables> = {},
): UseMutationResult<Job, ApiRequestError, AnalyzeRepositoryVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ repositoryId, body }: AnalyzeRepositoryVariables) =>
      analysis.analyzeRepository(repositoryId, body),
    meta: { errorMessage: "Could not queue the analysis." },
    onSuccess: (job, variables) => {
      // Seed the job cache so `useJobPolling(job.id)` has data before its first fetch.
      queryClient.setQueryData(queryKeys.jobs.detail(job.id), job);
      void queryClient.invalidateQueries({
        queryKey: queryKeys.jobs.listsForRepository(variables.repositoryId),
      });
      void queryClient.invalidateQueries({
        queryKey: queryKeys.repositories.detail(variables.repositoryId),
        exact: true,
      });

      const message = options.successMessage ?? "Analysis queued.";
      if (message !== null) {
        toast.success(message, { description: "Progress appears as the worker picks it up." });
      }
      options.onSuccess?.(job, variables);
    },
  });
}

/** Variables for {@link useSyncInstallation}. */
export interface SyncInstallationVariables {
  /** The CodeLens UUID of the `github_installations` row, **not** the numeric GitHub id. */
  installationId: UUID;
}

/**
 * `POST /github/installations/{id}/sync` — re-read the installation's repository list.
 *
 * Returns the repositories CodeLens now tracks, so the list is replaced wholesale.
 * 502 means GitHub itself failed; 503 means the App is not configured.
 */
export function useSyncInstallation(
  options: RepositoryMutationOptions<Repository[], SyncInstallationVariables> = {},
): UseMutationResult<Repository[], ApiRequestError, SyncInstallationVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ installationId }: SyncInstallationVariables) =>
      github.syncInstallation(installationId),
    meta: { errorMessage: "Could not sync the installation." },
    onSuccess: (synced, variables) => {
      // A sync can connect and disconnect repositories, so the whole tree is suspect.
      void queryClient.invalidateQueries({ queryKey: queryKeys.repositories.all });
      void queryClient.invalidateQueries({ queryKey: queryKeys.github.all });

      const message =
        options.successMessage ??
        `Synced ${String(synced.length)} ${synced.length === 1 ? "repository" : "repositories"}.`;
      if (message !== null) {
        toast.success(message);
      }
      options.onSuccess?.(synced, variables);
    },
  });
}
