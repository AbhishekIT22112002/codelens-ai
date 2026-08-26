/**
 * Code intelligence: the dependency graph, the symbol index, the file tree and file source.
 *
 * These back the architecture view and the code explorer. Conventions are the ones
 * documented at the top of `useRepositories.ts`.
 *
 * ## Node ids are strings, not UUIDs
 *
 * A {@link import("@/types").GraphNode}'s `id` is the analyzer's canonical form —
 * `"{file_path}::{qualified_name}"` for a symbol, `"file::{file_path}"` for a file node. The
 * same string is what `root` accepts, so expanding a node is
 * `useGraph(repoId, { root: node.id, depth: 1 })`.
 *
 * ## Truncation is a successful answer
 *
 * `limit` defaults to 500 symbol nodes server-side and caps at 5000. A response with
 * `truncated: true` answered a query that was too broad — say so in the UI and offer a
 * narrower `root` or `depth`. It is not an error, and `isError` will be false.
 */

import { useQuery, type UseQueryResult } from "@tanstack/react-query";

import { graph as graphApi } from "@/api";
import type { ApiRequestError } from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import type {
  CodeSymbol,
  FileContent,
  FileTreeNode,
  GraphParams,
  GraphResponse,
  Page,
  SymbolDetail,
  SymbolListParams,
  UUID,
} from "@/types";

/** Per-call overrides accepted by every hook in this file. */
export interface GraphQueryOptions {
  /**
   * Hold the request back even when the ids are present.
   *
   * Worth using here more than anywhere else: a 5000-node graph and a whole file tree are
   * the two most expensive reads in the product, so a collapsed panel should not fetch one.
   */
  enabled?: boolean;
  /** Override the client-wide 30s staleness window (ms). */
  staleTime?: number;
}

/** Stands in for an id that is not known yet; never fetched (see `useRepositories.ts`). */
const ABSENT_ID = "" as UUID;

function hasId(id: UUID | undefined | null): id is UUID {
  return typeof id === "string" && id !== "";
}

/* ========================================================================== */
/* The graph                                                                  */
/* ========================================================================== */

/**
 * `GET /repositories/{id}/graph` — a slice of the dependency graph.
 *
 * `direction` picks the half that matters: `"in"` = dependents (what breaks if `root`
 * changes), `"out"` = dependencies (what `root` relies on), `"both"` (default) = the
 * neighbourhood. Omit `root` for the most connected slice of the whole graph.
 *
 * `stats` carries `node_count`, `edge_count`, `max_depth` and `cycle_count`; `cycles` lists
 * the rings of node ids the architecture view highlights.
 */
export function useGraph(
  repositoryId: UUID | undefined,
  params?: GraphParams,
  options: GraphQueryOptions = {},
): UseQueryResult<GraphResponse, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.graph(id, params),
    queryFn: () => graphApi.graph(id, params),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/**
 * `GET /repositories/{id}/dependencies` — the outward walk only.
 *
 * Same response as {@link useGraph}, but the traversal always goes outward, so `direction`
 * is not accepted. Use this for "what does this rely on"; use
 * `useGraph(id, { direction: "in" })` for "what relies on this".
 */
export function useDependencies(
  repositoryId: UUID | undefined,
  params?: Omit<GraphParams, "direction">,
  options: GraphQueryOptions = {},
): UseQueryResult<GraphResponse, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.dependencies(id, params),
    queryFn: () => graphApi.dependencies(id, params),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/* ========================================================================== */
/* Symbols                                                                    */
/* ========================================================================== */

/**
 * `GET /repositories/{id}/symbols` — one page of the symbol index.
 *
 * Filter by name (`q`, case-insensitive over name and qualified name), by `type`, or to a
 * single `file` (an exact repository-relative path). When `q` is given, `limit` (`1..200`,
 * default 100) sizes the ranked candidate pool the page is cut from — it is **not** the page
 * size, which stays `page_size`.
 *
 * For search-as-you-type use `useSearch` instead; it debounces and keeps the previous
 * results on screen while the next request is in flight.
 */
export function useSymbols(
  repositoryId: UUID | undefined,
  params?: SymbolListParams,
  options: GraphQueryOptions = {},
): UseQueryResult<Page<CodeSymbol>, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.symbols(id, params),
    queryFn: () => graphApi.symbols(id, params),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/**
 * `GET /repositories/{id}/symbols/{symbolId}` — one symbol, fully enriched.
 *
 * The symbol plus its `metrics` (complexity, fan-in/out, maintainability), its `callers`,
 * `callees` and `imports`, the HTTP `endpoints` it backs, the `tests` that cover it, and its
 * `source` text. Fires only when **both** ids are known.
 */
export function useSymbol(
  repositoryId: UUID | undefined,
  symbolId: UUID | undefined,
  options: GraphQueryOptions = {},
): UseQueryResult<SymbolDetail, ApiRequestError> {
  const repoId = repositoryId ?? ABSENT_ID;
  const symId = symbolId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.symbol(repoId, symId),
    queryFn: () => graphApi.symbol(repoId, symId),
    enabled: hasId(repositoryId) && hasId(symbolId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/* ========================================================================== */
/* Files                                                                      */
/* ========================================================================== */

/**
 * `GET /repositories/{id}/files` — the whole file tree of the latest indexed version.
 *
 * Directories carry `children`; files carry `language`, `size_bytes` and `loc`. Returned in
 * one shot rather than lazily per directory, so the explorer filters client-side with no
 * further round trips — which also means this is a big response, and the default 30s
 * staleness window is raised to five minutes: a file tree only changes when a commit is
 * indexed, and that path already invalidates this key.
 */
export function useFileTree(
  repositoryId: UUID | undefined,
  options: GraphQueryOptions = {},
): UseQueryResult<FileTreeNode[], ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.repositories.files(id),
    queryFn: () => graphApi.files(id),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime ?? 5 * 60_000,
  });
}

/**
 * `GET /repositories/{id}/files/content` — one file's source.
 *
 * The path travels as the `path` query parameter, so slashes need no escaping.
 * `truncated: true` means the file exceeded the server's size cap and `content` holds only a
 * prefix — say so above the editor rather than silently showing a partial file. `symbols`
 * are the file's symbols, ready to drive a gutter or an outline.
 *
 * @param path Repository-relative path, e.g. `"backend/app/main.py"`.
 */
export function useFileContent(
  repositoryId: UUID | undefined,
  path: string | undefined,
  options: GraphQueryOptions = {},
): UseQueryResult<FileContent, ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  const filePath = path ?? "";
  return useQuery({
    queryKey: queryKeys.repositories.file(id, filePath),
    queryFn: () => graphApi.fileContent(id, filePath),
    enabled: hasId(repositoryId) && filePath !== "" && (options.enabled ?? true),
    // Source at a given indexed commit is immutable, so a tab revisited during a session
    // should never re-fetch. A new index invalidates the repository prefix anyway.
    staleTime: options.staleTime ?? 5 * 60_000,
  });
}
