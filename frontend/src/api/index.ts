/**
 * The API layer's front door.
 *
 * Every domain module is re-exported as a namespace, so a call site reads as
 * `<resource>.<operation>` and the resource is never ambiguous:
 *
 * ```ts
 * import { repositories, pullRequests, graph } from "@/api";
 *
 * const page = await repositories.list({ page: 1, page_size: 20 });
 * const pr = await pullRequests.detail(prId);
 * const slice = await graph.graph(repoId, { root: nodeId, depth: 2 });
 * ```
 *
 * Namespaces rather than flat re-exports because half these modules have a `list`, a
 * `detail` and an `analyze`; flattening them would either collide or force prefixed names
 * that repeat the module in every call.
 *
 * The transport helpers are re-exported flat, because there is only ever one of each:
 * `get` / `post` / `patch` / `del` for one-off calls, `subscribeToJob` for the progress
 * stream, and `ApiRequestError` for narrowing in a `catch`.
 */

export * as analysis from "./analysis";
export * as assistant from "./assistant";
export * as auth from "./auth";
export * as github from "./github";
export * as graph from "./graph";
export * as impact from "./impact";
export * as pullRequests from "./pullRequests";
export * as repositories from "./repositories";
export * as search from "./search";

export {
  api,
  ApiRequestError,
  apiUrl,
  API_BASE_URL,
  AUTH_STORAGE_KEY,
  clearPersistedAuth,
  del,
  get,
  getServiceHealth,
  getServiceReadiness,
  getStoredToken,
  JOB_STREAM_STALL_TIMEOUT_MS,
  LOGIN_ROUTE,
  NO_RESPONSE_STATUS,
  patch,
  post,
  readPersistedAuth,
  REQUEST_TIMEOUT_MS,
  serializeParams,
  subscribeToJob,
} from "./client";

export type {
  JobStreamEventName,
  JobSubscriptionHandlers,
  JobSubscriptionOptions,
  PersistedAuthEnvelope,
  PersistedAuthState,
} from "./client";

export { ENDPOINTS } from "./endpoints";
