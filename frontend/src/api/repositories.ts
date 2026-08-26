/**
 * Repositories — `app/api/v1/repositories.py`.
 *
 * The connected-repository CRUD plus the two aggregate reads the dashboard is built on:
 * the health scorecard and the hotspot list.
 *
 * A repository's *contents* live in sibling modules, matching the backend's own split:
 * `graph.ts` for files, symbols and the dependency graph, `analysis.ts` for indexing jobs,
 * `pullRequests.ts` for its pull requests, `search.ts`, `impact.ts` and `assistant.ts` for
 * the rest.
 */

import { del, get, patch, post } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
import type {
  Hotspot,
  HotspotParams,
  Page,
  Repository,
  RepositoryCreate,
  RepositoryDetail,
  RepositoryHealth,
  RepositoryListParams,
  RepositoryUpdate,
  UUID,
} from "@/types";

/**
 * `GET /repositories` — one page of connected repositories.
 *
 * `page` is 1-based and `page_size` is capped at 100 by the server. Disconnected
 * repositories are hidden unless `include_inactive` is set.
 */
export async function list(params?: RepositoryListParams): Promise<Page<Repository>> {
  return get<Page<Repository>>(ENDPOINTS.repositories.list, { params });
}

/**
 * `POST /repositories` — connect a repository.
 *
 * Exactly one of `full_name` (through a GitHub App installation) or `clone_url` (a public
 * repository, no installation needed) must be supplied. Answers 201; 409 means it is
 * already connected, 404 that GitHub does not expose it to the installation.
 *
 * Connecting does not index anything — follow up with `analysis.analyzeRepository`.
 */
export async function create(body: RepositoryCreate): Promise<Repository> {
  return post<Repository>(ENDPOINTS.repositories.create, body);
}

/**
 * `GET /repositories/{id}` — the repository page's whole payload.
 *
 * A {@link RepositoryDetail}: the repository, its `latest_version`, aggregate `stats`,
 * `open_pr_count` and `last_analysis` — enough to render the overview without a second
 * round trip.
 */
export async function detail(repositoryId: UUID): Promise<RepositoryDetail> {
  return get<RepositoryDetail>(ENDPOINTS.repositories.detail(repositoryId));
}

/**
 * `PATCH /repositories/{id}` — change settings.
 *
 * Send only the keys you are changing: an omitted key is left untouched, while an explicit
 * `null` clears the column. Requires an admin or owner.
 */
export async function update(
  repositoryId: UUID,
  body: RepositoryUpdate,
): Promise<Repository> {
  return patch<Repository>(ENDPOINTS.repositories.update(repositoryId), body);
}

/**
 * `DELETE /repositories/{id}` — disconnect.
 *
 * Answers 204 with no body. Requires an admin or owner.
 */
export async function remove(repositoryId: UUID): Promise<void> {
  return del(ENDPOINTS.repositories.remove(repositoryId));
}

/**
 * `GET /repositories/{id}/health` — the health scorecard.
 *
 * Every score is `0..100`. Higher is better for `health_score`, `security_score` and
 * `test_score`; worse for `risk_score` and `complexity_score`. Also carries the
 * `high_risk_modules` table and the `trend` series for the chart.
 */
export async function health(repositoryId: UUID): Promise<RepositoryHealth> {
  return get<RepositoryHealth>(ENDPOINTS.repositories.health(repositoryId));
}

/**
 * `GET /repositories/{id}/hotspots` — files combining high complexity, churn and centrality.
 *
 * Ranked by `hotspot_score` (`0..100`), descending. `limit` is `1..200` (default 20) and
 * `min_score` drops everything below a floor.
 */
export async function hotspots(
  repositoryId: UUID,
  params?: HotspotParams,
): Promise<Hotspot[]> {
  return get<Hotspot[]>(ENDPOINTS.repositories.hotspots(repositoryId), { params });
}
