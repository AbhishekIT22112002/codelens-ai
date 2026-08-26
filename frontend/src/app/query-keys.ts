/**
 * The query-key factory: one place that decides what "the same data" means.
 *
 * Every key is built here, never inline at a `useQuery` call site. Two hooks that spell the
 * same key differently silently fetch twice and invalidate neither; a mutation that
 * invalidates a key nobody uses silently does nothing. Both bugs look like "the UI is
 * stale sometimes", which is the worst kind to chase.
 *
 * ## Keys are hierarchical, and invalidation is by prefix
 *
 * TanStack Query matches `invalidateQueries` by prefix, so the nesting *is* the
 * invalidation API. Every key starts with a stable literal, and repository sub-resources
 * sit under that repository's detail key:
 *
 * ```ts
 * // Everything about every repository — after a bulk sync.
 * queryClient.invalidateQueries({ queryKey: queryKeys.repositories.all });
 *
 * // Just the list pages, leaving the open repository's graph alone.
 * queryClient.invalidateQueries({ queryKey: queryKeys.repositories.lists() });
 *
 * // One repository and everything derived from it — after an index job completes.
 * queryClient.invalidateQueries({ queryKey: queryKeys.repositories.detail(repoId) });
 *
 * // One exact cache entry.
 * queryClient.invalidateQueries({ queryKey: queryKeys.repositories.health(repoId), exact: true });
 * ```
 *
 * ## Parameters
 *
 * Filter objects go through {@link stableParams}, which drops `undefined` and `null` and
 * sorts keys, so `{ page: 1 }` and `{ page: 1, status: undefined }` are one cache entry
 * rather than two. Pass the same params object you pass to the API function — that is the
 * whole contract.
 *
 * @example
 * const { data } = useQuery({
 *   queryKey: queryKeys.pullRequests.list(repoId, { status: "open", page }),
 *   queryFn: () => pullRequests.list(repoId, { status: "open", page }),
 * });
 */

import type {
  ConversationListParams,
  FindingListParams,
  GraphParams,
  HotspotParams,
  ImpactRequest,
  InstallationListParams,
  JobListParams,
  MessageListParams,
  PullRequestListParams,
  RepositoryListParams,
  SearchParams,
  SemanticSearchRequest,
  SymbolListParams,
  UUID,
} from "@/types";

/* ========================================================================== */
/* Parameter normalisation                                                    */
/* ========================================================================== */

/** A normalised filter object, safe to embed in a query key. */
export type StableParams = Readonly<Record<string, unknown>>;

const EMPTY_PARAMS: StableParams = Object.freeze({});

/**
 * Normalise a filter object so equivalent filters produce one cache entry.
 *
 * - `undefined` and `null` values are dropped, so an unset filter is indistinguishable
 *   from an absent one.
 * - Keys are sorted, and string arrays are sorted too: every array parameter in this API
 *   (`types`, `symbol_types`, `relationship_types`) is a set, so `["calls", "uses"]` and
 *   `["uses", "calls"]` mean the same query and should hit the same cache entry.
 *
 * Exported because a hook that composes its own params may want to normalise before
 * comparing them.
 *
 * Takes `object` rather than `Record<string, unknown>` so the API's parameter interfaces
 * (which have no index signature, and so are not assignable to a `Record`) can be passed
 * straight through.
 */
export function stableParams(params?: object): StableParams {
  if (params === undefined) {
    return EMPTY_PARAMS;
  }

  // The only widening in this module: an interface has no index signature, so its entries
  // have to be read through a structural view of the same object.
  const entries = Object.entries(params as Record<string, unknown>).filter(
    ([, value]) => value !== undefined && value !== null,
  );
  if (entries.length === 0) {
    return EMPTY_PARAMS;
  }
  entries.sort(([left], [right]) => (left < right ? -1 : left > right ? 1 : 0));

  const normalised: Record<string, unknown> = {};
  for (const [key, value] of entries) {
    normalised[key] =
      Array.isArray(value) && value.every((item) => typeof item === "string")
        ? [...(value as string[])].sort()
        : value;
  }
  return normalised;
}

/* ========================================================================== */
/* Roots                                                                      */
/* ========================================================================== */

const AUTH_ROOT = ["auth"] as const;
const GITHUB_ROOT = ["github"] as const;
const REPOSITORIES_ROOT = ["repositories"] as const;
const PULL_REQUESTS_ROOT = ["pull-requests"] as const;
const JOBS_ROOT = ["jobs"] as const;
const SEARCH_ROOT = ["search"] as const;
const IMPACT_ROOT = ["impact"] as const;
const CONVERSATIONS_ROOT = ["conversations"] as const;
const HEALTH_ROOT = ["service-health"] as const;

/* ========================================================================== */
/* Auth                                                                       */
/* ========================================================================== */

/** Session identity. */
export const auth = {
  /** Prefix for everything auth-related. */
  all: AUTH_ROOT,
  /** `GET /auth/me`. Not a function: there is exactly one current user. */
  me: [...AUTH_ROOT, "me"] as const,
} as const;

/* ========================================================================== */
/* GitHub App                                                                 */
/* ========================================================================== */

/** GitHub App installations. */
export const github = {
  all: GITHUB_ROOT,
  /** `GET /github/installations`. */
  installations: (params?: InstallationListParams) =>
    [...GITHUB_ROOT, "installations", stableParams(params)] as const,
  /** `GET /github/install` — the install URL, keyed by the post-install landing path. */
  installUrl: (redirectTo?: string) =>
    [...GITHUB_ROOT, "install-url", redirectTo ?? null] as const,
} as const;

/* ========================================================================== */
/* Repositories                                                               */
/* ========================================================================== */

/**
 * Repositories and everything derived from one.
 *
 * Sub-resources nest under `detail(id)`, so invalidating a repository after an index job
 * finishes also refreshes its health, hotspots, graph, symbols and file tree — which is
 * exactly what a new commit index changes.
 */
export const repositories = {
  /** Prefix for every repository query. */
  all: REPOSITORIES_ROOT,

  /** Prefix for the paginated lists only, leaving open detail views untouched. */
  lists: () => [...REPOSITORIES_ROOT, "list"] as const,
  /** `GET /repositories`. */
  list: (params?: RepositoryListParams) =>
    [...REPOSITORIES_ROOT, "list", stableParams(params)] as const,

  /** Prefix for every single-repository query. */
  details: () => [...REPOSITORIES_ROOT, "detail"] as const,
  /** `GET /repositories/{id}` — and the prefix for everything below. */
  detail: (repositoryId: UUID) => [...REPOSITORIES_ROOT, "detail", repositoryId] as const,

  /** `GET /repositories/{id}/health`. */
  health: (repositoryId: UUID) =>
    [...REPOSITORIES_ROOT, "detail", repositoryId, "health"] as const,
  /** `GET /repositories/{id}/hotspots`. */
  hotspots: (repositoryId: UUID, params?: HotspotParams) =>
    [...REPOSITORIES_ROOT, "detail", repositoryId, "hotspots", stableParams(params)] as const,
  /** `GET /repositories/{id}/analysis` — the latest indexed version. */
  analysis: (repositoryId: UUID) =>
    [...REPOSITORIES_ROOT, "detail", repositoryId, "analysis"] as const,

  /** `GET /repositories/{id}/graph`. */
  graph: (repositoryId: UUID, params?: GraphParams) =>
    [...REPOSITORIES_ROOT, "detail", repositoryId, "graph", stableParams(params)] as const,
  /** `GET /repositories/{id}/dependencies` — the outward-only walk. */
  dependencies: (repositoryId: UUID, params?: Omit<GraphParams, "direction">) =>
    [
      ...REPOSITORIES_ROOT,
      "detail",
      repositoryId,
      "dependencies",
      stableParams(params),
    ] as const,

  /** `GET /repositories/{id}/symbols`. */
  symbols: (repositoryId: UUID, params?: SymbolListParams) =>
    [...REPOSITORIES_ROOT, "detail", repositoryId, "symbols", stableParams(params)] as const,
  /** `GET /repositories/{id}/symbols/{symbolId}`. */
  symbol: (repositoryId: UUID, symbolId: UUID) =>
    [...REPOSITORIES_ROOT, "detail", repositoryId, "symbol", symbolId] as const,

  /** `GET /repositories/{id}/files` — the whole file tree. */
  files: (repositoryId: UUID) =>
    [...REPOSITORIES_ROOT, "detail", repositoryId, "files"] as const,
  /** `GET /repositories/{id}/files/content` — one file's source. */
  file: (repositoryId: UUID, path: string) =>
    [...REPOSITORIES_ROOT, "detail", repositoryId, "file", path] as const,
} as const;

/* ========================================================================== */
/* Pull requests                                                              */
/* ========================================================================== */

/**
 * Pull requests, their risk analysis and their findings.
 *
 * Rooted at `["pull-requests"]` rather than under the owning repository, so a completed
 * analysis job can refresh every PR view with one `invalidateQueries` — the list rows carry
 * denormalised risk, so they go stale at the same moment the detail view does.
 */
export const pullRequests = {
  /** Prefix for every pull-request query. */
  all: PULL_REQUESTS_ROOT,

  /** Prefix for every list page, across repositories. */
  lists: () => [...PULL_REQUESTS_ROOT, "list"] as const,
  /** Prefix for one repository's list pages. */
  listsForRepository: (repositoryId: UUID) =>
    [...PULL_REQUESTS_ROOT, "list", repositoryId] as const,
  /** `GET /repositories/{id}/pull-requests`. */
  list: (repositoryId: UUID, params?: PullRequestListParams) =>
    [...PULL_REQUESTS_ROOT, "list", repositoryId, stableParams(params)] as const,

  /** Prefix for every single-PR query. */
  details: () => [...PULL_REQUESTS_ROOT, "detail"] as const,
  /** `GET /pull-requests/{id}` — and the prefix for its risk and findings. */
  detail: (pullRequestId: UUID) =>
    [...PULL_REQUESTS_ROOT, "detail", pullRequestId] as const,

  /** `GET /pull-requests/{id}/risk`. */
  risk: (pullRequestId: UUID) =>
    [...PULL_REQUESTS_ROOT, "detail", pullRequestId, "risk"] as const,
  /**
   * `GET /pull-requests/{id}/findings`.
   *
   * The params belong in the key: `min_confidence: 0` and the default `0.7` return
   * genuinely different sets, and the "show what the gate dropped" toggle flips between
   * them.
   */
  findings: (pullRequestId: UUID, params?: FindingListParams) =>
    [...PULL_REQUESTS_ROOT, "detail", pullRequestId, "findings", stableParams(params)] as const,
} as const;

/* ========================================================================== */
/* Jobs                                                                       */
/* ========================================================================== */

/**
 * Analysis jobs.
 *
 * Separate root so a progress event can refresh job state without touching the repository
 * data it is in the middle of rebuilding.
 */
export const jobs = {
  /** Prefix for every job query. */
  all: JOBS_ROOT,
  /** Prefix for every job-detail query. */
  details: () => [...JOBS_ROOT, "detail"] as const,
  /** `GET /jobs/{id}`. */
  detail: (jobId: UUID) => [...JOBS_ROOT, "detail", jobId] as const,
  /** Prefix for one repository's job history. */
  listsForRepository: (repositoryId: UUID) => [...JOBS_ROOT, "list", repositoryId] as const,
  /** `GET /repositories/{id}/jobs`. */
  list: (repositoryId: UUID, params?: JobListParams) =>
    [...JOBS_ROOT, "list", repositoryId, stableParams(params)] as const,
} as const;

/* ========================================================================== */
/* Search                                                                     */
/* ========================================================================== */

/**
 * Search keys. Callable for the common keyword case.
 *
 * ```ts
 * queryKeys.search(repoId, { q: term, kind: "symbol" })
 * queryKeys.search.semantic(repoId, { query: term, limit: 20 })
 * queryClient.removeQueries({ queryKey: queryKeys.search.all });
 * ```
 */
export const search = Object.assign(
  /** `GET /repositories/{id}/search` — keyword search. */
  (repositoryId: UUID, params: SearchParams) =>
    [...SEARCH_ROOT, "keyword", repositoryId, stableParams(params)] as const,
  {
    /** Prefix for every search query. Search results are cheap to drop wholesale. */
    all: SEARCH_ROOT,
    /** Prefix for one repository's search results, keyword and semantic. */
    repository: (repositoryId: UUID) => [...SEARCH_ROOT, repositoryId] as const,
    /** `GET /repositories/{id}/search` — keyword search, spelled out. */
    keyword: (repositoryId: UUID, params: SearchParams) =>
      [...SEARCH_ROOT, "keyword", repositoryId, stableParams(params)] as const,
    /** `POST /repositories/{id}/semantic-search`. */
    semantic: (repositoryId: UUID, body: SemanticSearchRequest) =>
      [...SEARCH_ROOT, "semantic", repositoryId, stableParams(body)] as const,
  },
);

/* ========================================================================== */
/* Impact analysis                                                            */
/* ========================================================================== */

/**
 * Impact-analysis keys. Callable for the usual repository-scoped request.
 *
 * The repository id is a key segment of its own rather than part of the params blob, so
 * `invalidateQueries({ queryKey: queryKeys.impact.repository(repoId) })` drops every blast
 * radius computed against a stale index.
 */
export const impact = Object.assign(
  /** `POST /repositories/{id}/impact-analysis`. */
  (repositoryId: UUID, request: Omit<ImpactRequest, "repository_id">) =>
    [...IMPACT_ROOT, repositoryId, stableParams(request)] as const,
  {
    /** Prefix for every impact query. */
    all: IMPACT_ROOT,
    /** Prefix for one repository's impact queries. */
    repository: (repositoryId: UUID) => [...IMPACT_ROOT, repositoryId] as const,
  },
);

/* ========================================================================== */
/* Assistant conversations                                                    */
/* ========================================================================== */

/**
 * Assistant conversation keys. Callable for one repository's thread list.
 *
 * ```ts
 * queryKeys.conversations(repoId, { mine: true })
 * queryKeys.conversations.messages(conversationId)
 * ```
 */
export const conversations = Object.assign(
  /** `GET /repositories/{id}/conversations`. */
  (repositoryId: UUID, params?: ConversationListParams) =>
    [...CONVERSATIONS_ROOT, "list", repositoryId, stableParams(params)] as const,
  {
    /** Prefix for every conversation query. */
    all: CONVERSATIONS_ROOT,
    /** Prefix for one repository's thread lists. */
    listsForRepository: (repositoryId: UUID) =>
      [...CONVERSATIONS_ROOT, "list", repositoryId] as const,
    /** `GET /conversations/{id}/messages`. */
    messages: (conversationId: UUID, params?: MessageListParams) =>
      [...CONVERSATIONS_ROOT, "messages", conversationId, stableParams(params)] as const,
  },
);

/* ========================================================================== */
/* Service health                                                             */
/* ========================================================================== */

/** Liveness and readiness probes. Rooted separately from a repository's health score. */
export const serviceHealth = {
  all: HEALTH_ROOT,
  /** `GET /health`. */
  live: [...HEALTH_ROOT, "live"] as const,
  /** `GET /health/ready`. */
  ready: [...HEALTH_ROOT, "ready"] as const,
} as const;

/* ========================================================================== */
/* Aggregate                                                                  */
/* ========================================================================== */

/**
 * Every key factory, in one import.
 *
 * ```ts
 * import { queryKeys } from "@/app/query-keys";
 * ```
 *
 * The individual namespaces are exported too, for a module that only needs one.
 */
export const queryKeys = {
  auth,
  github,
  repositories,
  pullRequests,
  jobs,
  search,
  impact,
  conversations,
  serviceHealth,
} as const;

export default queryKeys;
