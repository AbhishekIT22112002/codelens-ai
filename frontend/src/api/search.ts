/**
 * Search — `app/api/v1/search.py`.
 *
 * Two retrieval paths over the same {@link SearchResponse} envelope.
 *
 * {@link search} is keyword: a `GET`, cheap, good for the command palette and
 * search-as-you-type (debounce with `SEARCH_DEBOUNCE_MS` from `@/lib/constants`).
 * {@link semanticSearch} is a `POST` — the body carries filters that do not fit a query
 * string — and answers natural-language questions over embedded code chunks.
 *
 * **Read `mode` on the way back.** Semantic search degrades to keyword search when the
 * vector store is unavailable, and says so by answering `mode: "keyword"` instead of
 * `"semantic"` or `"hybrid"`. That is a success, not an error, but the UI should admit it
 * rather than claim a semantic match. `kind: "chunk"` hits only ever come from the
 * semantic path.
 */

import { get, post } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
import type { SearchParams, SearchResponse, SemanticSearchRequest, UUID } from "@/types";

/**
 * `GET /repositories/{id}/search` — keyword search over symbols and file paths.
 *
 * `q` is required (`1..512` characters). `kind` narrows to `"symbol"` or `"file"`; omit it
 * for both. `limit` is `1..100`, default 20. `highlights` on each hit are the matched
 * fragments, in document order, for client-side emphasis.
 */
export async function search(
  repositoryId: UUID,
  params: SearchParams,
): Promise<SearchResponse> {
  return get<SearchResponse>(ENDPOINTS.repositories.search(repositoryId), { params });
}

/**
 * `POST /repositories/{id}/semantic-search` — embedding search over code chunks.
 *
 * `query` is `1..2000` characters. Narrow with `language`, `symbol_types`, `path_prefix`
 * or a `min_score` relevance floor, and pin a specific indexed commit with `commit_sha`
 * (the latest indexed version otherwise).
 */
export async function semanticSearch(
  repositoryId: UUID,
  body: SemanticSearchRequest,
): Promise<SearchResponse> {
  return post<SearchResponse>(ENDPOINTS.repositories.semanticSearch(repositoryId), body);
}
