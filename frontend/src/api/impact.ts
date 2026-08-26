/**
 * Impact analysis — `app/api/v1/impact.py`.
 *
 * "What breaks if I change this?" Given one root symbol, the API walks the dependency
 * graph and returns its blast radius: the transitive `dependents`, what the root itself
 * relies on (`dependencies`), the HTTP `endpoints` and `tests` in the fallout, any
 * `cycles` it sits in, and a renderable `graph` covering both directions.
 *
 * Two spellings of the same operation. {@link analyze} takes the repository id in the
 * body; {@link analyzeInRepository} takes it in the path and ignores the body's copy.
 * Prefer the path form when the repository is already in scope — a mismatched pair is
 * exactly the sort of bug that only shows up with two repositories open.
 *
 * Both are `POST` because the request carries a relationship-type filter, and both need a
 * root: supply `symbol_id` (exact) or `qualified_name` (resolved), or the API answers 422.
 */

import { post } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
import type { ImpactRequest, ImpactResult, UUID } from "@/types";

/**
 * `POST /impact-analysis` — the repository-agnostic form.
 *
 * `body.repository_id` selects the repository. `max_depth` is `1..10` (default 5);
 * `relationship_types` restricts which edges are followed.
 */
export async function analyze(body: ImpactRequest): Promise<ImpactResult> {
  return post<ImpactResult>(ENDPOINTS.impact.analyze, body);
}

/**
 * `POST /repositories/{id}/impact-analysis` — the repository-scoped form.
 *
 * Identical result. The path id is authoritative, so this overrides `body.repository_id`
 * with `repositoryId` rather than trusting the caller to keep the two in step.
 */
export async function analyzeInRepository(
  repositoryId: UUID,
  body: Omit<ImpactRequest, "repository_id"> & Partial<Pick<ImpactRequest, "repository_id">>,
): Promise<ImpactResult> {
  return post<ImpactResult>(ENDPOINTS.repositories.impactAnalysis(repositoryId), {
    ...body,
    repository_id: repositoryId,
  });
}
