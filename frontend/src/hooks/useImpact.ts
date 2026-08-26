/**
 * Impact analysis — "what breaks if I change this?"
 *
 * Given one root symbol the API walks the dependency graph and returns its blast radius: the
 * transitive `dependents`, what the root itself relies on (`dependencies`), the HTTP
 * `endpoints` and `tests` in the fallout, any `cycles` it sits in, and a renderable `graph`
 * covering both directions.
 *
 * ## Why a POST is modelled as a query
 *
 * `POST /repositories/{id}/impact-analysis` is a **pure read**: the same repository, root and
 * depth always produce the same answer, and nothing is created. It is a POST only because
 * the relationship-type filter does not fit a query string. So the primary hook here is a
 * `useQuery` — cacheable, deduplicated, and refetched when a new index invalidates it —
 * with {@link useRunImpactAnalysis} kept for the explicit "compute it now" button, which
 * seeds the same cache entry.
 *
 * A root is mandatory: supply `symbol_id` (exact) or `qualified_name` (resolved), or the
 * API answers 422. {@link useImpact} therefore stays disabled until one is present.
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { impact } from "@/api";
import type { ApiRequestError } from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import type { ImpactRequest, ImpactResult, UUID } from "@/types";

/**
 * An impact request without its repository id, which travels in the path instead.
 *
 * `max_depth` is `1..10` (default 5 server-side); `relationship_types` restricts which
 * edges are followed.
 */
export type ImpactRootRequest = Omit<ImpactRequest, "repository_id">;

/** Options for {@link useImpact}. */
export interface ImpactQueryOptions {
  /** Hold the request back even when a repository and a root are present. */
  enabled?: boolean;
  /** Override the staleness window (ms). Defaults to 5 minutes — see below. */
  staleTime?: number;
  /**
   * Keep the previous blast radius on screen while a new one is computed. Default `true`.
   *
   * Dragging a depth slider from 3 to 5 should deepen a graph, not blank the panel and
   * redraw it. `isPlaceholderData` tells the view to dim rather than skeleton.
   */
  keepPreviousData?: boolean;
}

/** Stands in for an id that is not known yet; never fetched (see `useRepositories.ts`). */
const ABSENT_ID = "" as UUID;

/** No root selected. Module-level so an unset request always hashes to one key. */
const NO_REQUEST: ImpactRootRequest = Object.freeze({});

function hasId(id: UUID | undefined | null): id is UUID {
  return typeof id === "string" && id !== "";
}

/**
 * Whether a request identifies a root the API will accept.
 *
 * Exported because the panel that builds the request wants to disable its own submit button
 * for exactly this reason.
 */
export function hasImpactRoot(request: ImpactRootRequest | undefined | null): boolean {
  if (request === undefined || request === null) {
    return false;
  }
  const bySymbolId = typeof request.symbol_id === "string" && request.symbol_id !== "";
  const byQualifiedName =
    typeof request.qualified_name === "string" && request.qualified_name.trim() !== "";
  return bySymbolId || byQualifiedName;
}

/* ========================================================================== */
/* Read                                                                       */
/* ========================================================================== */

/**
 * `POST /repositories/{id}/impact-analysis` — the blast radius of one symbol.
 *
 * Stays idle until both a repository and a root are known, so a panel can mount before the
 * user has picked a symbol.
 *
 * The staleness window is five minutes rather than the client-wide 30s: a blast radius is a
 * pure function of the indexed graph, and the only thing that changes it is a new index —
 * which invalidates `queryKeys.impact.repository(id)` through `invalidateJobTargets`.
 *
 * @param repositoryId Repository the root lives in.
 * @param request Root plus traversal options; see {@link ImpactRootRequest}.
 */
export function useImpact(
  repositoryId: UUID | undefined,
  request?: ImpactRootRequest,
  options: ImpactQueryOptions = {},
): UseQueryResult<ImpactResult, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  const body = request ?? NO_REQUEST;
  const keepPreviousData = options.keepPreviousData ?? true;

  return useQuery({
    queryKey: queryKeys.impact(id, body),
    queryFn: () => impact.analyzeInRepository(id, body),
    enabled: hasId(repositoryId) && hasImpactRoot(request) && (options.enabled ?? true),
    staleTime: options.staleTime ?? 5 * 60_000,
    placeholderData: keepPreviousData ? (previous) => previous : undefined,
  });
}

/* ========================================================================== */
/* Explicit run                                                               */
/* ========================================================================== */

/** Variables for {@link useRunImpactAnalysis}. */
export interface RunImpactAnalysisVariables {
  repositoryId: UUID;
  request: ImpactRootRequest;
}

/** Per-call overrides accepted by {@link useRunImpactAnalysis}. */
export interface ImpactMutationOptions<TData, TVariables> {
  /** Runs after the result has been written into the query cache. */
  onSuccess?: (data: TData, variables: TVariables) => void;
}

/**
 * Compute a blast radius on demand, writing it into the cache {@link useImpact} reads.
 *
 * For a "Run analysis" button on a form the user is still editing, where firing a query per
 * keystroke would be wrong. After this resolves, a `useImpact` mounted with the same
 * repository and request renders instantly from the cache.
 *
 * No success toast: the result on screen *is* the feedback. Failures are toasted centrally
 * by `app/query-client.ts` as everywhere else.
 */
export function useRunImpactAnalysis(
  options: ImpactMutationOptions<ImpactResult, RunImpactAnalysisVariables> = {},
): UseMutationResult<ImpactResult, ApiRequestError, RunImpactAnalysisVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ repositoryId, request }: RunImpactAnalysisVariables) =>
      impact.analyzeInRepository(repositoryId, request),
    meta: { errorMessage: "Could not compute the impact of that symbol." },
    onSuccess: (result, variables) => {
      queryClient.setQueryData(queryKeys.impact(variables.repositoryId, variables.request), result);
      options.onSuccess?.(result, variables);
    },
  });
}
