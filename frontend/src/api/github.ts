/**
 * GitHub App installation — `app/api/v1/github.py`.
 *
 * Three of the module's four routes are callable from the SPA. The fourth,
 * `GET /github/callback`, is where GitHub redirects the *browser* after an install: it
 * answers with a 302 back into the dashboard, so it is navigated to, never fetched. The
 * webhook receiver (`POST /webhooks/github`) is GitHub-to-server only and has no client
 * function at all.
 *
 * The connect flow: {@link installUrl} → navigate the browser there → GitHub returns to
 * `/github/callback` → the dashboard reloads {@link installations} and
 * {@link syncInstallation} to discover repositories.
 */

import { get, post } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
import type {
  GitHubRepositorySummary,
  InstallUrlResponse,
  Installation,
  InstallationListParams,
  Repository,
  UUID,
} from "@/types";

/**
 * `GET /github/install` — where to send the browser to install the GitHub App.
 *
 * Returns the URL rather than redirecting, so the caller can open it in a new tab and keep
 * the dashboard mounted. Answers 503 when the App is not configured, which is the honest
 * signal for a deployment running without GitHub credentials.
 *
 * @param redirectTo Dashboard path to land on afterwards, e.g. `"/repositories"`.
 */
export async function installUrl(redirectTo?: string): Promise<InstallUrlResponse> {
  return get<InstallUrlResponse>(ENDPOINTS.github.install, {
    params: { redirect_to: redirectTo },
  });
}

/**
 * `GET /github/installations` — the App installations linked to this organization.
 *
 * `suspended_at` and `deleted_at` are the two states worth surfacing: a suspended
 * installation stops delivering webhooks, and a deleted one only appears when
 * `include_deleted` is set.
 */
export async function installations(params?: InstallationListParams): Promise<Installation[]> {
  return get<Installation[]>(ENDPOINTS.github.installations, { params });
}

/**
 * `POST /github/installations/{id}/sync` — re-read the installation's repository list.
 *
 * Returns the repositories CodeLens now tracks for it, so the caller can replace its
 * cached list wholesale. `installationId` is the CodeLens UUID of the
 * `github_installations` row, **not** the numeric GitHub installation id. 502 means
 * GitHub itself failed; 503 means the App is not configured.
 */
/**
 * `GET /github/installations/{id}/available` — what could be imported.
 *
 * Reads only: nothing is connected as a side effect. `is_connected` marks the ones
 * CodeLens already tracks, so the list can show them as imported rather than offering
 * to import them again.
 */
export async function availableRepositories(
  installationId: UUID,
): Promise<GitHubRepositorySummary[]> {
  return get<GitHubRepositorySummary[]>(ENDPOINTS.github.availableRepositories(installationId));
}

export async function syncInstallation(installationId: UUID): Promise<Repository[]> {
  return post<Repository[]>(ENDPOINTS.github.syncInstallation(installationId));
}
