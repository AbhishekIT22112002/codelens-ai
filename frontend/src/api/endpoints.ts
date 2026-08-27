/**
 * Every API path, in one place.
 *
 * Paths are **relative to the API base URL** (`VITE_API_URL ?? "/api/v1"`, see
 * `api/client.ts`), so they never carry the `/api/v1` prefix themselves. They mirror
 * `docs/engineering/build-contract.md` section 5 and `docs/openapi.json` exactly.
 *
 * No other module may contain a URL string literal — import from here instead, so a
 * route rename is a one-line change.
 */

import type { UUID } from "@/types";

/**
 * Percent-encode a path segment.
 *
 * Ids are UUIDs and are safe already, but file paths and qualified names are not, and a
 * raw `/` or `#` in a segment would silently re-route the request.
 */
function seg(value: string | number): string {
  return encodeURIComponent(String(value));
}

export const ENDPOINTS = {
  auth: {
    register: "/auth/register",
    login: "/auth/login",
    logout: "/auth/logout",
    me: "/auth/me",
  },

  github: {
    /** Returns the GitHub App installation URL to send the browser to. */
    install: "/github/install",
    /** GitHub redirects the *browser* here; the SPA never calls it with fetch. */
    callback: "/github/callback",
    installations: "/github/installations",
    /** `installation_id` is the CodeLens UUID of the installation row. */
    syncInstallation: (installationId: UUID): string =>
      `/github/installations/${seg(installationId)}/sync`,
    /** Repositories the installation can see, whether or not CodeLens tracks them. */
    availableRepositories: (installationId: UUID): string =>
      `/github/installations/${seg(installationId)}/available`,
  },

  webhooks: {
    /** GitHub posts here. Listed for completeness; the SPA never calls it. */
    github: "/webhooks/github",
  },

  repositories: {
    list: "/repositories",
    create: "/repositories",
    detail: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}`,
    update: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}`,
    remove: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}`,
    health: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/health`,
    hotspots: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/hotspots`,

    /** `POST` — enqueues a repository index job, answers 202 with the job. */
    analyze: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/analyze`,
    /** `GET` — the latest indexed `RepositoryVersion`, or 404 if never indexed. */
    analysis: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/analysis`,
    jobs: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/jobs`,

    graph: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/graph`,
    dependencies: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/dependencies`,
    symbols: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/symbols`,
    symbol: (repositoryId: UUID, symbolId: UUID): string =>
      `/repositories/${seg(repositoryId)}/symbols/${seg(symbolId)}`,
    files: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/files`,
    /** The file path goes in the `path` **query** parameter, not the URL. */
    fileContent: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/files/content`,

    search: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/search`,
    semanticSearch: (repositoryId: UUID): string =>
      `/repositories/${seg(repositoryId)}/semantic-search`,

    impactAnalysis: (repositoryId: UUID): string =>
      `/repositories/${seg(repositoryId)}/impact-analysis`,

    pullRequests: (repositoryId: UUID): string =>
      `/repositories/${seg(repositoryId)}/pull-requests`,

    assistant: (repositoryId: UUID): string => `/repositories/${seg(repositoryId)}/assistant`,
    conversations: (repositoryId: UUID): string =>
      `/repositories/${seg(repositoryId)}/conversations`,
  },

  jobs: {
    detail: (jobId: UUID): string => `/jobs/${seg(jobId)}`,
    /**
     * `text/event-stream` progress feed.
     *
     * The path is load-bearing: `infrastructure/nginx/nginx.conf` disables proxy
     * buffering for `^/api/(v[0-9]+/)?jobs/[^/]+/events/?$` only.
     */
    events: (jobId: UUID): string => `/jobs/${seg(jobId)}/events`,
    retry: (jobId: UUID): string => `/jobs/${seg(jobId)}/retry`,
    cancel: (jobId: UUID): string => `/jobs/${seg(jobId)}/cancel`,
  },

  pullRequests: {
    detail: (pullRequestId: UUID): string => `/pull-requests/${seg(pullRequestId)}`,
    sync: (repositoryId: UUID): string =>
      `/repositories/${seg(repositoryId)}/pull-requests/sync`,
    analyze: (pullRequestId: UUID): string => `/pull-requests/${seg(pullRequestId)}/analyze`,
    risk: (pullRequestId: UUID): string => `/pull-requests/${seg(pullRequestId)}/risk`,
    findings: (pullRequestId: UUID): string => `/pull-requests/${seg(pullRequestId)}/findings`,
  },

  impact: {
    /** Repository-agnostic form; the repository id travels in the body. */
    analyze: "/impact-analysis",
  },

  conversations: {
    messages: (conversationId: UUID): string => `/conversations/${seg(conversationId)}/messages`,
  },

  health: {
    live: "/health",
    ready: "/health/ready",
  },
} as const;

export default ENDPOINTS;
