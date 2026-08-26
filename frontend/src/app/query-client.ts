/**
 * The TanStack Query client: caching policy and the one place errors become visible.
 *
 * ## Caching policy
 *
 * | Option                 | Value | Why                                                     |
 * | ---------------------- | ----- | ------------------------------------------------------- |
 * | `staleTime`            | 30s   | Indexed data changes when a commit lands, not per second. Navigating back to a repository inside half a minute should be instant. |
 * | `gcTime`               | 5min  | Long enough that the graph and file tree survive a detour into a PR and back; short enough that a 5000-node graph is not kept forever. |
 * | `retry`                | 1     | One retry absorbs a dropped connection. See below for why a 4xx never gets one. |
 * | `refetchOnWindowFocus` | off   | This is a reading tool. Refetching a graph or a diff because the user alt-tabbed back would move the ground under them mid-thought. |
 *
 * **A 4xx is never retried.** Nothing about repeating an identical request fixes a 404, a
 * 403, or a 422 — the retry just doubles the latency before the error state appears. A 5xx
 * or a transport failure gets exactly one more attempt. Cancellations get none.
 *
 * ## Errors
 *
 * `QueryCache` and `MutationCache` carry the global `onError` handlers — in v5 that is the
 * only place a client-wide error hook lives, since `defaultOptions.queries.onError` was
 * removed. Every rejection has already been normalised to an `ApiRequestError` by
 * `api/client.ts`, so the toast can show `error.message` verbatim: it is the server's own
 * `error.message`, written to be read by a human.
 *
 * Two failures are deliberately silent — a cancelled request (the component simply went
 * away) and a 401 (the interceptor is already redirecting to `/login`, and a toast would
 * flash past on the way out).
 *
 * Opt out or override per query with `meta`:
 *
 * ```ts
 * useQuery({
 *   queryKey: queryKeys.repositories.analysis(repoId),
 *   queryFn: () => analysis.latestAnalysis(repoId),
 *   // 404 just means "never indexed"; the empty state says it better than a toast.
 *   meta: { silenceError: true },
 * });
 *
 * useMutation({
 *   mutationFn: () => repositories.remove(repoId),
 *   meta: { errorMessage: "Could not disconnect the repository." },
 * });
 * ```
 */

import { MutationCache, QueryCache, QueryClient } from "@tanstack/react-query";

import { ApiRequestError } from "@/api/client";
import { toast } from "@/components/ui/toast";

/** Data is considered fresh for this long (ms). */
export const DEFAULT_STALE_TIME_MS = 30_000;

/** Unused cache entries are dropped after this long (ms). */
export const DEFAULT_GC_TIME_MS = 5 * 60_000;

/** Extra attempts after the first failure. */
export const DEFAULT_RETRY_COUNT = 1;

/**
 * Per-query and per-mutation error options, set through `meta`.
 *
 * Extends `Record<string, unknown>`, so `meta` still accepts unrelated keys — this only
 * documents and types the two the error handler reads.
 */
export interface CodeLensQueryMeta extends Record<string, unknown> {
  /** Shown instead of the server's message. Use when the server's wording lacks context. */
  errorMessage?: string;
  /** Suppress the toast entirely — the view renders the failure itself. */
  silenceError?: boolean;
}

declare module "@tanstack/react-query" {
  interface Register {
    queryMeta: CodeLensQueryMeta;
    mutationMeta: CodeLensQueryMeta;
  }
}

/**
 * Whether a failure is worth one more attempt.
 *
 * Exported so a hook that overrides `retry` can build on the same rule instead of
 * re-deriving it.
 */
export function shouldRetry(failureCount: number, error: unknown): boolean {
  if (failureCount >= DEFAULT_RETRY_COUNT) {
    return false;
  }
  const apiError = ApiRequestError.from(error);
  if (apiError.isCanceled || apiError.isClientError) {
    return false;
  }
  return true;
}

/** Resolve the message to show, or `undefined` to stay silent. */
function toastMessage(error: unknown, meta: CodeLensQueryMeta | undefined): string | undefined {
  if (meta?.silenceError === true) {
    return undefined;
  }
  const apiError = ApiRequestError.from(error);
  if (apiError.isCanceled || apiError.isUnauthorized) {
    return undefined;
  }
  return meta?.errorMessage ?? apiError.message;
}

/**
 * Build a fresh client.
 *
 * Tests want an isolated cache per case; the app wants the {@link queryClient} singleton
 * below so a remount does not throw the cache away.
 */
export function createQueryClient(): QueryClient {
  return new QueryClient({
    queryCache: new QueryCache({
      onError: (error, query) => {
        const message = toastMessage(error, query.meta);
        if (message !== undefined) {
          // Keyed by query hash so a refetch loop replaces its toast instead of stacking.
          toast.error(message, { id: `query-error:${query.queryHash}` });
        }
      },
    }),

    mutationCache: new MutationCache({
      onError: (error, _variables, _onMutateResult, mutation) => {
        const message = toastMessage(error, mutation.meta);
        if (message !== undefined) {
          toast.error(message);
        }
      },
    }),

    defaultOptions: {
      queries: {
        staleTime: DEFAULT_STALE_TIME_MS,
        gcTime: DEFAULT_GC_TIME_MS,
        retry: shouldRetry,
        refetchOnWindowFocus: false,
        // A reconnect is worth a refetch — unlike a focus change, it means the client was
        // genuinely offline and may have missed something.
        refetchOnReconnect: true,
        refetchOnMount: true,
      },
      mutations: {
        // Never automatic: enqueueing an analysis twice because a response was slow is
        // worse than showing the error and letting the user press the button again.
        retry: 0,
      },
    },
  });
}

/** The client the app mounts in `app/providers.tsx`. */
export const queryClient: QueryClient = createQueryClient();

export default queryClient;
