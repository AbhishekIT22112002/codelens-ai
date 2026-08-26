/**
 * Dependency graph, symbols and files — `app/api/v1/graph.py`.
 *
 * The code-intelligence reads: the graph the architecture view renders, the symbol index
 * the explorer searches, and the file tree and source text Monaco displays.
 *
 * ## Node ids
 *
 * A {@link GraphNode}'s `id` is the analyzer's canonical form —
 * `"{file_path}::{qualified_name}"` for a symbol, `"file::{file_path}"` for a file node.
 * The same string is what `root` accepts, so expanding a node is
 * `graph(repoId, { root: node.id, depth: 1 })`. A bare or qualified name works too.
 *
 * ## Truncation is normal
 *
 * `limit` defaults to 500 symbol nodes and caps at 5000. A response with
 * `truncated: true` is a successful answer to a query that was too broad — say so in the
 * UI and offer a narrower `root` or `depth`, rather than treating it as an error.
 */

import { get } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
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

/**
 * `GET /repositories/{id}/graph` — a slice of the dependency graph.
 *
 * `direction` picks the half you care about: `"in"` = dependents (what breaks if `root`
 * changes), `"out"` = dependencies (what `root` relies on), `"both"` (the default) = the
 * neighbourhood. Omit `root` for the most connected slice of the whole graph.
 *
 * `stats` carries `node_count`, `edge_count`, `max_depth` and `cycle_count`; `cycles`
 * lists the rings of node ids, which the architecture view highlights.
 */
export async function graph(
  repositoryId: UUID,
  params?: GraphParams,
): Promise<GraphResponse> {
  return get<GraphResponse>(ENDPOINTS.repositories.graph(repositoryId), { params });
}

/**
 * `GET /repositories/{id}/dependencies` — the outward walk only.
 *
 * Same response as {@link graph}, but the traversal always goes outward, so `direction` is
 * not accepted. Use this for "what does this rely on"; use `graph(…, {direction: "in"})`
 * for "what relies on this".
 */
export async function dependencies(
  repositoryId: UUID,
  params?: Omit<GraphParams, "direction">,
): Promise<GraphResponse> {
  return get<GraphResponse>(ENDPOINTS.repositories.dependencies(repositoryId), { params });
}

/**
 * `GET /repositories/{id}/symbols` — one page of the symbol index.
 *
 * Filter by name (`q`, case-insensitive over name and qualified name), by `type`, or to a
 * single `file` (an exact repository-relative path). When `q` is given, `limit` (`1..200`,
 * default 100) sizes the ranked candidate pool the page is cut from — it is not the page
 * size, which stays `page_size`.
 */
export async function symbols(
  repositoryId: UUID,
  params?: SymbolListParams,
): Promise<Page<CodeSymbol>> {
  return get<Page<CodeSymbol>>(ENDPOINTS.repositories.symbols(repositoryId), { params });
}

/**
 * `GET /repositories/{id}/symbols/{symbolId}` — one symbol, fully enriched.
 *
 * A {@link SymbolDetail}: the symbol plus its `metrics` (complexity, fan-in/out,
 * maintainability), its `callers`, `callees` and `imports`, the HTTP `endpoints` it backs,
 * the `tests` that cover it, and its `source` text.
 */
export async function symbol(
  repositoryId: UUID,
  symbolId: UUID,
): Promise<SymbolDetail> {
  return get<SymbolDetail>(ENDPOINTS.repositories.symbol(repositoryId, symbolId));
}

/**
 * `GET /repositories/{id}/files` — the whole file tree of the latest indexed version.
 *
 * A nested array of {@link FileTreeNode}: directories carry `children`, files carry
 * `language`, `size_bytes` and `loc`. Returned in one shot rather than lazily per
 * directory, so the explorer can filter client-side without further round trips.
 */
export async function files(repositoryId: UUID): Promise<FileTreeNode[]> {
  return get<FileTreeNode[]>(ENDPOINTS.repositories.files(repositoryId));
}

/**
 * `GET /repositories/{id}/files/content` — one file's source.
 *
 * The path travels as the `path` **query** parameter, not in the URL, so slashes need no
 * escaping. `truncated: true` means the file exceeded the server's size cap and `content`
 * holds only a prefix — say so above the editor rather than silently showing a partial
 * file. `symbols` are the file's symbols, ready to drive a gutter or outline.
 *
 * @param path Repository-relative path, e.g. `"backend/app/main.py"`.
 */
export async function fileContent(
  repositoryId: UUID,
  path: string,
): Promise<FileContent> {
  return get<FileContent>(ENDPOINTS.repositories.fileContent(repositoryId), {
    params: { path },
  });
}
