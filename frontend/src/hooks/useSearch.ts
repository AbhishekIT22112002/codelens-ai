/**
 * Search-as-you-type over one repository, across both retrieval paths.
 *
 * Two very different requests behind one hook, because the *user* experience is one search
 * box with a toggle:
 *
 * - `mode: "symbol"` → `GET /repositories/{id}/search`. Keyword matching over symbol names
 *   and file paths. Cheap; this is what the command palette uses.
 * - `mode: "semantic"` → `POST /repositories/{id}/semantic-search`. Embedding search over
 *   code chunks; answers a natural-language question rather than matching an identifier.
 *
 * ## Read `mode` on the way back
 *
 * Semantic search **degrades to keyword search** when the vector store is unavailable, and
 * says so by answering `mode: "keyword"`. That is a success, not an error — but the UI must
 * admit it rather than claim a semantic match, which is what {@link UseSearchResult.degraded}
 * is for.
 *
 * ## Typing feel
 *
 * The term is debounced by {@link SEARCH_DEBOUNCE_MS} (250ms) and the previous hit list stays
 * on screen while the next request is in flight, so the list refines instead of flickering
 * through an empty state on every keystroke. `isDebouncing` and `isPlaceholderData` let a
 * view show a subtle "searching" affordance without ever blanking the results.
 */

import { useQuery, type UseQueryResult } from "@tanstack/react-query";

import { search as searchApi } from "@/api";
import type { ApiRequestError } from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import { useDebounce } from "@/hooks/useDebounce";
import { SEARCH_DEBOUNCE_MS } from "@/lib/constants";
import type {
  SearchHit,
  SearchMode as ApiSearchMode,
  SearchParams,
  SearchResponse,
  SemanticSearchRequest,
  UUID,
} from "@/types";

/* ========================================================================== */
/* Types                                                                      */
/* ========================================================================== */

/**
 * Which retrieval path to *ask for*.
 *
 * Distinct from `SearchMode` in `@/types`, which is what the server reports it actually
 * used (`"keyword" | "semantic" | "hybrid"`).
 */
export type UseSearchMode = "symbol" | "semantic";

/** Options for {@link useSearch}. */
export interface UseSearchOptions {
  /** Repository to search. Nothing fires until it is known. */
  repositoryId: UUID | undefined;
  /** The raw, undebounced term straight from the input. */
  query: string;
  /** Retrieval path. Default `"symbol"`. */
  mode?: UseSearchMode;
  /**
   * Keyword path only: narrow to `"symbol"` or `"file"` hits; both when omitted.
   * Ignored in semantic mode, where `kind` is always `"chunk"`.
   */
  kind?: SearchParams["kind"];
  /** `1..100`, default 20 server-side. */
  limit?: number;
  /**
   * Semantic path only: `language`, `symbol_types`, `path_prefix`, `min_score`,
   * `commit_sha`. Ignored in symbol mode.
   */
  semanticFilters?: Omit<SemanticSearchRequest, "query" | "limit">;
  /** Debounce window in ms. Default {@link SEARCH_DEBOUNCE_MS}. */
  debounceMs?: number;
  /** Shortest term worth a request. Default `2`. */
  minLength?: number;
  /** Hold the request back even when everything else is ready (a closed palette). */
  enabled?: boolean;
}

/** What {@link useSearch} returns. */
export interface UseSearchResult {
  /** Hits, in the server's ranked order. Never `undefined` — an empty array instead. */
  results: SearchHit[];
  /** Total matches the server found, which may exceed `results.length`. */
  total: number;
  /** Server-side latency in ms, worth showing next to the count. */
  tookMs: number | undefined;
  /** The retrieval path the server actually used. */
  responseMode: ApiSearchMode | undefined;
  /**
   * Semantic search was asked for and keyword search came back: the vector store is
   * unavailable. Say so ("showing keyword matches") rather than claiming a semantic match.
   */
  degraded: boolean;
  /** The debounced term these results correspond to — use it to highlight, not `query`. */
  submittedQuery: string;
  /** The debounce timer is pending: the user is still typing. */
  isDebouncing: boolean;
  /** Nothing is being requested: no repository, term too short, or disabled. */
  isIdle: boolean;
  /** First load for this term, with no previous results to show. */
  isLoading: boolean;
  /** A request is in flight, including one refining existing results. */
  isFetching: boolean;
  /** These results belong to the previous term; a fresher request is in flight. */
  isPlaceholderData: boolean;
  isError: boolean;
  error: ApiRequestError | null;
  /** Re-run the current search. */
  refetch: () => void;
}

/** Stands in for an id that is not known yet; never fetched (see `useRepositories.ts`). */
const ABSENT_ID = "" as UUID;

const EMPTY_HITS: SearchHit[] = [];

const DEFAULT_MIN_LENGTH = 2;

/* ========================================================================== */
/* The hook                                                                   */
/* ========================================================================== */

/**
 * Debounced repository search.
 *
 * @example
 * const [term, setTerm] = useState("");
 * const search = useSearch({ repositoryId, query: term, mode });
 *
 * <Input value={term} onChange={(e) => setTerm(e.target.value)} />
 * {search.isIdle ? <Hint /> : search.results.length === 0 && !search.isFetching
 *   ? <EmptyState title={`No matches for "${search.submittedQuery}"`} />
 *   : <HitList hits={search.results} dimmed={search.isPlaceholderData} />}
 */
export function useSearch(options: UseSearchOptions): UseSearchResult {
  const {
    repositoryId,
    query: rawQuery,
    mode = "symbol",
    kind,
    limit,
    semanticFilters,
    debounceMs = SEARCH_DEBOUNCE_MS,
    minLength = DEFAULT_MIN_LENGTH,
    enabled: enabledOption = true,
  } = options;

  // `useDebounce` from `@/hooks/useDebounce` is the project's one debounce primitive; a
  // second copy here would drift.
  const debouncedQuery = useDebounce(rawQuery, debounceMs).trim();
  const trimmedRaw = rawQuery.trim();
  const isDebouncing = debouncedQuery !== trimmedRaw;

  const id = repositoryId ?? ABSENT_ID;
  const hasRepository = typeof repositoryId === "string" && repositoryId !== "";
  const isLongEnough = debouncedQuery.length >= minLength;
  const enabled = enabledOption && hasRepository && isLongEnough;

  // The two paths differ in verb, body shape and key namespace, so the whole request is
  // resolved once here rather than branching at three separate call sites below.
  const isSemantic = mode === "semantic";
  const keywordParams: SearchParams = { q: debouncedQuery, kind, limit };
  const semanticBody: SemanticSearchRequest = {
    ...semanticFilters,
    query: debouncedQuery,
    limit,
  };

  const queryKey = isSemantic
    ? queryKeys.search.semantic(id, semanticBody)
    : queryKeys.search.keyword(id, keywordParams);

  const query: UseQueryResult<SearchResponse, ApiRequestError> = useQuery({
    queryKey,
    queryFn: () =>
      isSemantic ? searchApi.semanticSearch(id, semanticBody) : searchApi.search(id, keywordParams),
    enabled,
    // Results are cheap to re-run and go stale the moment a commit is indexed, but within a
    // single typing session backtracking a character should be instant.
    staleTime: 60_000,
    // Keep the previous hits on screen while the next term is in flight — but only within
    // the same repository and the same retrieval path, or the user would read one
    // repository's matches under another's heading.
    placeholderData: (previousData, previousQuery) => {
      if (previousQuery === undefined) {
        return undefined;
      }
      const previousKey = previousQuery.queryKey;
      const sameNamespace = previousKey[1] === (isSemantic ? "semantic" : "keyword");
      const sameRepository = previousKey[2] === id;
      return sameNamespace && sameRepository ? previousData : undefined;
    },
    // A search box is a poor place for a toast: the empty state says it better.
    meta: { silenceError: true },
  });

  const responseMode = query.data?.mode;

  return {
    results: query.data?.items ?? EMPTY_HITS,
    total: query.data?.total ?? query.data?.items?.length ?? 0,
    tookMs: query.data?.took_ms,
    responseMode,
    degraded: isSemantic && responseMode === "keyword",
    submittedQuery: debouncedQuery,
    isDebouncing: isDebouncing && enabledOption && hasRepository,
    isIdle: !enabled,
    isLoading: query.isLoading,
    isFetching: query.isFetching,
    isPlaceholderData: query.isPlaceholderData,
    isError: query.isError,
    error: query.error,
    refetch: () => {
      void query.refetch();
    },
  };
}
