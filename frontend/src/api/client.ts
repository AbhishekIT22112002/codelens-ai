/**
 * The HTTP transport: one axios instance, one error type, one SSE reader.
 *
 * Everything that talks to the CodeLens API goes through here. The domain modules next
 * to this file (`repositories.ts`, `graph.ts`, …) are thin, fully typed wrappers that
 * take their paths from {@link ENDPOINTS} and their shapes from `@/types`; this module
 * owns the parts that are easy to get subtly wrong.
 *
 * ## Three things every caller must know
 *
 * **1. The response interceptor unwraps the body.** `api.get(...)` resolves with the
 * parsed JSON body, *not* an `AxiosResponse`. Axios's own types cannot express that, so
 * always go through the typed helpers — {@link get}, {@link post}, {@link patch},
 * {@link del} — and never call `api.get()` / `api.post()` directly.
 *
 * ```ts
 * const page = await get<Page<Repository>>(ENDPOINTS.repositories.list, { params });
 * ```
 *
 * **2. Every rejection is an {@link ApiRequestError}.** Network failures, timeouts,
 * cancellations and API error envelopes all arrive as that one class, so a component only
 * ever needs `catch (error) { if (ApiRequestError.is(error)) … }`. A raw `AxiosError`
 * never escapes this module.
 *
 * **3. A 401 ends the session.** The response interceptor clears the persisted auth blob
 * and sends the browser to `/login` — except for the login and register calls themselves,
 * where a 401 is the answer to the form rather than an expired session.
 *
 * ## The persisted auth contract (shared with `stores/authStore`)
 *
 * The request interceptor reads the bearer token straight out of `localStorage` rather
 * than importing the Zustand store, because the store imports the API modules and the
 * cycle would leave one of them half-initialised at module-evaluation time. The key is
 * {@link AUTH_STORAGE_KEY} (`"codelens-auth"`) and the value is whatever
 * `zustand/middleware`'s `persist` writes — a JSON envelope:
 *
 * ```json
 * { "state": { "token": "eyJ…", "user": { … }, "isAuthenticated": true }, "version": 0 }
 * ```
 *
 * `authStore` must therefore persist under exactly that key, and its `partialize` must
 * keep `token`, `user` and `isAuthenticated` at the top level of `state`. Change either
 * and every request silently goes out unauthenticated. See {@link PersistedAuthState}.
 */

import axios, {
  AxiosError,
  type AxiosInstance,
  type AxiosRequestConfig,
  type AxiosResponse,
  type InternalAxiosRequestConfig,
} from "axios";

import { ENDPOINTS } from "@/api/endpoints";
import type {
  ApiErrorBody,
  ApiErrorDetail,
  HealthResponse,
  JobEvent,
  JobStreamError,
  ReadinessResponse,
  User,
  UUID,
} from "@/types";

/* ========================================================================== */
/* Configuration                                                              */
/* ========================================================================== */

/**
 * Base URL every request is resolved against.
 *
 * Falls back to a same-origin `/api/v1`, which is what the nginx reverse proxy serves in
 * Docker and what `vite.config.ts` proxies in development, so the app runs with an empty
 * `.env`.
 */
export const API_BASE_URL: string = import.meta.env.VITE_API_URL ?? "/api/v1";

/**
 * Per-request timeout (ms).
 *
 * Generous because a few reads are genuinely slow — a cold `POST /semantic-search`, a
 * 5000-node graph traversal, an assistant answer that waits on the LLM. Analysis itself
 * is never awaited over HTTP: it is enqueued as a job and followed with
 * {@link subscribeToJob}.
 */
export const REQUEST_TIMEOUT_MS = 30_000;

/** `localStorage` key the auth store persists under. Shared contract — do not change. */
export const AUTH_STORAGE_KEY = "codelens-auth";

/** Client-side route a rejected session is sent to. A router path, not an API path. */
export const LOGIN_ROUTE = "/login";

/**
 * How long the job stream may go silent before it is treated as dropped (ms).
 *
 * `GET /jobs/{id}/events` writes a `: ping` comment every 15s (`SSE_HEARTBEAT_SECONDS`
 * in `app/api/v1/jobs.py`) precisely so a long `ai_reasoning` stage cannot look like a
 * dead connection. Five missed heartbeats plus slack is therefore a real failure, not a
 * quiet job — and silence is never a completion, since the server always sends a terminal
 * `completed` / `failed` / `cancelled` frame before closing.
 */
export const JOB_STREAM_STALL_TIMEOUT_MS = 75_000;

/* ========================================================================== */
/* Persisted auth                                                             */
/* ========================================================================== */

/**
 * The slice of auth state that survives a reload.
 *
 * `stores/authStore` must persist exactly these three keys under
 * {@link AUTH_STORAGE_KEY}; the request interceptor reads `token` from here.
 */
export interface PersistedAuthState {
  /** Raw JWT access token, or `null` when signed out. */
  token: string | null;
  /** The signed-in user, kept so a reload can render the shell before `/auth/me` lands. */
  user: User | null;
  /** Convenience flag mirroring `token !== null`. */
  isAuthenticated: boolean;
}

/** The envelope `zustand/middleware`'s `persist` writes around {@link PersistedAuthState}. */
export interface PersistedAuthEnvelope {
  state: Partial<PersistedAuthState>;
  version?: number;
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  return typeof value === "object" && value !== null
    ? (value as Record<string, unknown>)
    : undefined;
}

/**
 * Read the persisted auth blob.
 *
 * Tolerant by design: a malformed, truncated or hand-edited value must sign the user out
 * rather than throw during module evaluation. Accepts both the `persist` envelope and a
 * bare `{ token, user }` object, so a store that opts out of the middleware still works.
 *
 * @returns The persisted state, or `null` when nothing usable is stored.
 */
export function readPersistedAuth(): PersistedAuthState | null {
  if (typeof localStorage === "undefined") {
    return null;
  }
  let raw: string | null;
  try {
    raw = localStorage.getItem(AUTH_STORAGE_KEY);
  } catch {
    // Safari in private mode throws on access rather than returning null.
    return null;
  }
  if (raw === null || raw === "") {
    return null;
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return null;
  }

  const outer = asRecord(parsed);
  if (outer === undefined) {
    return null;
  }
  const inner = asRecord(outer["state"]) ?? outer;
  const token = inner["token"];
  const user = asRecord(inner["user"]);

  return {
    token: typeof token === "string" && token !== "" ? token : null,
    user: user === undefined ? null : (user as unknown as User),
    isAuthenticated: inner["isAuthenticated"] === true,
  };
}

/** The bearer token, or `null` when the user is signed out. */
export function getStoredToken(): string | null {
  return readPersistedAuth()?.token ?? null;
}

/**
 * Drop the persisted session.
 *
 * Called on any 401 outside the login/register calls. `authStore` should also reset its
 * in-memory state — this only removes the durable copy.
 */
export function clearPersistedAuth(): void {
  if (typeof localStorage === "undefined") {
    return;
  }
  try {
    localStorage.removeItem(AUTH_STORAGE_KEY);
  } catch {
    // Nothing sensible to do: the session is being torn down anyway.
  }
}

/* ========================================================================== */
/* Errors                                                                     */
/* ========================================================================== */

/** Sentinel status for failures that never reached the server (network, timeout, abort). */
export const NO_RESPONSE_STATUS = 0;

/**
 * Every failure the API layer can produce, in one shape.
 *
 * Mirrors the server's error envelope — `{"error": {code, message, status_code, details,
 * request_id}}`, produced by the exception handlers in `app/main.py` — and stretches to
 * cover the failures that have no envelope at all: DNS errors, timeouts, aborted
 * requests, and a reverse proxy answering with HTML.
 *
 * @example
 * try {
 *   await repositories.create({ full_name: value });
 * } catch (error) {
 *   if (ApiRequestError.is(error) && error.status === 409) {
 *     setFieldError("full_name", "That repository is already connected.");
 *   } else {
 *     toast.error(ApiRequestError.from(error).message);
 *   }
 * }
 */
export class ApiRequestError extends Error {
  /** HTTP status, or {@link NO_RESPONSE_STATUS} when the request never got a response. */
  readonly status: number;

  /** Machine-readable code: the server's `error.code`, or a synthetic transport code. */
  readonly code: string;

  /** Field-level validation errors (422), or the server's free-form detail object. */
  readonly details: ApiErrorDetail[] | Record<string, unknown> | null;

  /** Correlation id echoed by the API, worth surfacing in a support message. */
  readonly requestId: string | null;

  constructor(options: {
    message: string;
    status?: number;
    code?: string;
    details?: ApiErrorDetail[] | Record<string, unknown> | null;
    requestId?: string | null;
    cause?: unknown;
  }) {
    super(options.message, { cause: options.cause });
    this.name = "ApiRequestError";
    this.status = options.status ?? NO_RESPONSE_STATUS;
    this.code = options.code ?? "unknown_error";
    this.details = options.details ?? null;
    this.requestId = options.requestId ?? null;
  }

  /** The request never reached the server, or the answer never came back. */
  get isNetworkError(): boolean {
    return this.status === NO_RESPONSE_STATUS && this.code !== "canceled";
  }

  /** The request was aborted (component unmounted, query cancelled). Not worth showing. */
  get isCanceled(): boolean {
    return this.code === "canceled";
  }

  /** Missing, expired or invalid bearer token. The session has already been cleared. */
  get isUnauthorized(): boolean {
    return this.status === 401;
  }

  /** The caller is authenticated but not allowed to do this. */
  get isForbidden(): boolean {
    return this.status === 403;
  }

  /** No such resource in the caller's organization. Also how cross-tenant ids look. */
  get isNotFound(): boolean {
    return this.status === 404;
  }

  /** Request-shaped problem (4xx). Retrying without changing the request cannot help. */
  get isClientError(): boolean {
    return this.status >= 400 && this.status < 500;
  }

  /** Server-side problem (5xx). Worth one retry. */
  get isServerError(): boolean {
    return this.status >= 500;
  }

  /**
   * Field-level validation errors, ready to hang off form inputs.
   *
   * Empty for anything that is not a 422 carrying a Pydantic detail array. `loc` is the
   * document path FastAPI reports, e.g. `["body", "password"]`.
   */
  get fieldErrors(): ApiErrorDetail[] {
    return Array.isArray(this.details) ? this.details : [];
  }

  /** Narrow an `unknown` from a `catch` block. */
  static is(value: unknown): value is ApiRequestError {
    return value instanceof ApiRequestError;
  }

  /**
   * Normalise anything thrown by axios (or by us) into an {@link ApiRequestError}.
   *
   * Safe to call on a value that is already one — it is returned untouched.
   */
  static from(error: unknown): ApiRequestError {
    if (ApiRequestError.is(error)) {
      return error;
    }
    if (axios.isCancel(error)) {
      return new ApiRequestError({
        message: "Request cancelled.",
        code: "canceled",
        cause: error,
      });
    }
    if (axios.isAxiosError(error)) {
      return fromAxiosError(error);
    }
    if (error instanceof Error) {
      return new ApiRequestError({ message: error.message, cause: error });
    }
    return new ApiRequestError({ message: "Unexpected error.", cause: error });
  }
}

/** Pull the `{"error": {...}}` envelope out of a response body, if it is one. */
function readErrorEnvelope(data: unknown): ApiErrorBody | undefined {
  const inner = asRecord(asRecord(data)?.["error"]);
  if (inner === undefined || typeof inner["message"] !== "string") {
    return undefined;
  }
  return inner as unknown as ApiErrorBody;
}

/**
 * Best-effort message for a body that is not our envelope.
 *
 * Covers a bare FastAPI `{"detail": …}` (which the handlers in `app/main.py` should
 * prevent, but a 404 from the ASGI router itself still produces) and the plain text or
 * HTML a reverse proxy returns for a 502/504.
 */
function readFallbackMessage(data: unknown): string | undefined {
  if (typeof data === "string") {
    const trimmed = data.trim();
    // An HTML error page is noise in a toast; the status line reads better.
    return trimmed === "" || trimmed.startsWith("<") ? undefined : trimmed.slice(0, 500);
  }
  const detail = asRecord(data)?.["detail"];
  if (typeof detail === "string" && detail !== "") {
    return detail;
  }
  if (Array.isArray(detail)) {
    const first = asRecord(detail[0])?.["msg"];
    if (typeof first === "string" && first !== "") {
      return first;
    }
  }
  return undefined;
}

function fromAxiosError(error: AxiosError): ApiRequestError {
  const response = error.response;

  if (response === undefined) {
    const timedOut = error.code === AxiosError.ECONNABORTED || error.code === AxiosError.ETIMEDOUT;
    return new ApiRequestError({
      message: timedOut
        ? `The request timed out after ${Math.round(REQUEST_TIMEOUT_MS / 1000)}s.`
        : "Could not reach the CodeLens API. Check your connection and try again.",
      code: timedOut ? "timeout" : "network_error",
      cause: error,
    });
  }

  const envelope = readErrorEnvelope(response.data);
  if (envelope !== undefined) {
    return new ApiRequestError({
      message: envelope.message,
      status: envelope.status_code ?? response.status,
      code: envelope.code ?? `http_${response.status}`,
      details: envelope.details ?? null,
      requestId: envelope.request_id ?? null,
      cause: error,
    });
  }

  return new ApiRequestError({
    message:
      readFallbackMessage(response.data) ??
      `Request failed with status ${response.status}${
        response.statusText === "" ? "" : ` (${response.statusText})`
      }.`,
    status: response.status,
    code: `http_${response.status}`,
    cause: error,
  });
}

/* ========================================================================== */
/* Query-string serialisation                                                 */
/* ========================================================================== */

/**
 * Serialise query parameters the way FastAPI reads them.
 *
 * Axios's default serialiser writes a repeated parameter as `types[]=calls&types[]=uses`,
 * which FastAPI does not recognise — a `list[RelationshipType]` query parameter is filled
 * from **repeated bare keys** (`types=calls&types=uses`). Getting this wrong is silent:
 * the filter is simply ignored and the graph comes back unfiltered. `undefined` and
 * `null` entries are dropped so callers can spread optional filters without pruning them
 * first.
 */
export function serializeParams(params: Record<string, unknown>): string {
  const search = new URLSearchParams();

  const append = (key: string, value: unknown): void => {
    if (value === undefined || value === null) {
      return;
    }
    if (value instanceof Date) {
      search.append(key, value.toISOString());
      return;
    }
    if (typeof value === "boolean") {
      search.append(key, value ? "true" : "false");
      return;
    }
    if (typeof value === "number") {
      if (Number.isFinite(value)) {
        search.append(key, String(value));
      }
      return;
    }
    if (typeof value === "string") {
      search.append(key, value);
      return;
    }
    // Objects have no query-string spelling in this API; JSON is the least surprising.
    search.append(key, JSON.stringify(value));
  };

  for (const [key, value] of Object.entries(params)) {
    if (Array.isArray(value)) {
      for (const item of value) {
        append(key, item);
      }
    } else {
      append(key, value);
    }
  }

  return search.toString();
}

/* ========================================================================== */
/* The instance                                                               */
/* ========================================================================== */

/**
 * The configured axios instance.
 *
 * Exported for interceptor inspection and tests. **Do not call its verbs directly** — the
 * response interceptor has already replaced the `AxiosResponse` with its body, so the
 * declared return types lie. Use {@link get} / {@link post} / {@link patch} / {@link del}.
 */
export const api: AxiosInstance = axios.create({
  baseURL: API_BASE_URL,
  timeout: REQUEST_TIMEOUT_MS,
  headers: { Accept: "application/json", "Content-Type": "application/json" },
  paramsSerializer: { serialize: serializeParams },
});

api.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const token = getStoredToken();
  if (token !== null) {
    config.headers.set("Authorization", `Bearer ${token}`);
  }
  return config;
});

/** Whether a 401 on this path is a failed sign-in rather than an expired session. */
function isAuthAttempt(url: string | undefined): boolean {
  if (url === undefined) {
    return false;
  }
  const path = url.split("?")[0] ?? url;
  return path.endsWith(ENDPOINTS.auth.login) || path.endsWith(ENDPOINTS.auth.register);
}

/** Send the browser to the login route, unless it is already there. */
function redirectToLogin(): void {
  if (typeof window === "undefined" || window.location.pathname === LOGIN_ROUTE) {
    return;
  }
  window.location.assign(LOGIN_ROUTE);
}

api.interceptors.response.use(
  (response: AxiosResponse): AxiosResponse => {
    // 204 (DELETE /repositories/{id}) and 205 carry no body; axios reports `""` for
    // those, which would type-launder into a caller expecting an object.
    if (response.status === 204 || response.status === 205 || response.data === "") {
      return undefined as unknown as AxiosResponse;
    }
    return response.data as AxiosResponse;
  },
  (error: unknown): Promise<never> => {
    const apiError = ApiRequestError.from(error);
    const url = axios.isAxiosError(error) ? error.config?.url : undefined;
    if (apiError.status === 401 && !isAuthAttempt(url)) {
      clearPersistedAuth();
      redirectToLogin();
    }
    return Promise.reject(apiError);
  },
);

/* ========================================================================== */
/* Typed helpers                                                              */
/* ========================================================================== */

/**
 * The single place the interceptor's unwrapping is reconciled with axios's types.
 *
 * `api.request` is declared to resolve with `AxiosResponse<T>`, but the response
 * interceptor returned `response.data`, so the value really is `T`.
 */
async function request<T>(config: AxiosRequestConfig): Promise<T> {
  return api.request(config) as unknown as Promise<T>;
}

/** `GET`, resolving with the parsed response body. */
export async function get<T>(url: string, config?: AxiosRequestConfig): Promise<T> {
  return request<T>({ ...config, method: "GET", url });
}

/** `POST`, resolving with the parsed response body. */
export async function post<T>(
  url: string,
  data?: unknown,
  config?: AxiosRequestConfig,
): Promise<T> {
  return request<T>({ ...config, method: "POST", url, data });
}

/** `PATCH`, resolving with the parsed response body. */
export async function patch<T>(
  url: string,
  data?: unknown,
  config?: AxiosRequestConfig,
): Promise<T> {
  return request<T>({ ...config, method: "PATCH", url, data });
}

/**
 * `DELETE`.
 *
 * Named `del` because `delete` is a reserved word. Defaults to `void` because every
 * delete in this API answers 204 with no body.
 */
export async function del<T = void>(url: string, config?: AxiosRequestConfig): Promise<T> {
  return request<T>({ ...config, method: "DELETE", url });
}

/**
 * Resolve a path from {@link ENDPOINTS} to a fully qualified URL.
 *
 * Needed wherever the request does not go through axios — the SSE stream below, and any
 * link the browser navigates to itself. A relative base (the `/api/v1` default) is
 * resolved against the current origin.
 */
export function apiUrl(path: string): string {
  const base = API_BASE_URL.replace(/\/+$/, "");
  const joined = `${base}${path.startsWith("/") ? path : `/${path}`}`;
  if (/^[a-z][a-z0-9+.-]*:\/\//i.test(joined) || typeof window === "undefined") {
    return joined;
  }
  return new URL(joined, window.location.origin).toString();
}

/* ========================================================================== */
/* Service health                                                             */
/* ========================================================================== */

/**
 * `GET /health` — cheap liveness probe. Touches no external dependency.
 *
 * Lives beside the transport rather than in a domain module because it probes the
 * transport itself and is the only endpoint that needs no authentication.
 */
export async function getServiceHealth(): Promise<HealthResponse> {
  return get<HealthResponse>(ENDPOINTS.health.live);
}

/**
 * `GET /health/ready` — per-component readiness.
 *
 * Answers `"degraded"` (not an error) when an optional component is down, so a settings
 * or status view can explain *why* semantic search fell back to keyword search.
 */
export async function getServiceReadiness(): Promise<ReadinessResponse> {
  return get<ReadinessResponse>(ENDPOINTS.health.ready);
}

/* ========================================================================== */
/* Job progress stream (SSE)                                                  */
/* ========================================================================== */

/** Named frames the job stream emits that carry a {@link JobEvent}. */
export type JobStreamEventName = "progress" | "completed" | "failed" | "cancelled";

const JOB_STREAM_EVENT_NAMES: readonly string[] = [
  "progress",
  "completed",
  "failed",
  "cancelled",
];

/**
 * Callbacks for {@link subscribeToJob}. Every one is optional.
 *
 * Order for a frame that carries a {@link JobEvent}: `onEvent` first, then the
 * name-specific handler, then — for a terminal frame — `onClose`.
 */
export interface JobSubscriptionHandlers {
  /**
   * Every `JobEvent` frame, whatever its name.
   *
   * The natural place to write the job into the query cache, since one handler then
   * covers the on-connect snapshot, each progress step and the terminal frame.
   */
  onEvent?: (event: JobEvent, name: JobStreamEventName) => void;
  /** A non-terminal step. Also fires for the snapshot sent immediately on connect. */
  onProgress?: (event: JobEvent) => void;
  /** The job finished successfully. The stream closes straight after. */
  onCompleted?: (event: JobEvent) => void;
  /** The job failed or was dead-lettered. The stream closes straight after. */
  onFailed?: (event: JobEvent) => void;
  /** The job was cancelled. The stream closes straight after. */
  onCancelled?: (event: JobEvent) => void;
  /**
   * The stream broke, or the server sent an `error` frame.
   *
   * **Never a completion.** Fall back to polling `GET /jobs/{id}` (`POLL_INTERVAL_MS` in
   * `@/lib/constants`) — the job itself is almost certainly still running.
   */
  onError?: (error: JobStreamError) => void;
  /** Fires exactly once when the subscription ends — terminal frame, error, or unsubscribe. */
  onClose?: () => void;
}

/** Tuning for {@link subscribeToJob}. */
export interface JobSubscriptionOptions {
  /** Override {@link JOB_STREAM_STALL_TIMEOUT_MS}. Mostly useful in tests. */
  stallTimeoutMs?: number;
}

/** One parsed SSE frame. */
interface SseFrame {
  name: string;
  data: string;
}

/**
 * Parse one SSE frame (the text between two blank lines).
 *
 * Returns `undefined` for a frame with no `data` field — which is what the server's
 * `: ping` heartbeat is. A heartbeat still proves the connection is alive; that is
 * handled by the caller resetting the stall timer on received bytes, not here.
 */
function parseSseFrame(frame: string): SseFrame | undefined {
  let name = "message";
  const data: string[] = [];

  for (const line of frame.split("\n")) {
    if (line === "" || line.startsWith(":")) {
      continue;
    }
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }
    if (field === "event") {
      name = value;
    } else if (field === "data") {
      data.push(value);
    }
    // `id` and `retry` are ignored: this client does not resume with Last-Event-ID.
  }

  return data.length === 0 ? undefined : { name, data: data.join("\n") };
}

/** `event.data` when the listener was handed a `MessageEvent`, not a bare `Event`. */
function sseEventData(event: Event): string | undefined {
  const data = (event as MessageEvent<unknown>).data;
  return typeof data === "string" && data !== "" ? data : undefined;
}

/**
 * Follow one analysis job's progress until it reaches a terminal status.
 *
 * ```ts
 * useEffect(() => subscribeToJob(jobId, {
 *   onEvent: (event) => queryClient.setQueryData(queryKeys.jobs.detail(jobId), …),
 *   onCompleted: () => queryClient.invalidateQueries({ queryKey: queryKeys.repositories.all }),
 *   onError: () => setPolling(true),
 * }), [jobId]);
 * ```
 *
 * ## Transport
 *
 * `GET /jobs/{id}/events` is authenticated with `Authorization: Bearer`, and the
 * browser's `EventSource` cannot set request headers. So when a token is present — which
 * is every signed-in session — the stream is read with `fetch` + `ReadableStream`, which
 * can. `EventSource` is used when there is no token to attach, and when neither transport
 * exists `onError` fires immediately with `code: "unsupported"` so the caller falls back
 * to polling. Either way the observable behaviour is identical.
 *
 * ## Liveness
 *
 * The path matters: `infrastructure/nginx/nginx.conf` disables proxy buffering for
 * `^/api/(v[0-9]+/)?jobs/[^/]+/events/?$` and nothing else, which is why the URL comes
 * from `ENDPOINTS.jobs.events`. The server heartbeats every ~15s, so
 * {@link JOB_STREAM_STALL_TIMEOUT_MS} of silence is a dropped connection — reported
 * through `onError`, never as a completion.
 *
 * @param jobId The job to follow.
 * @param handlers Callbacks; see {@link JobSubscriptionHandlers}.
 * @param options Optional tuning.
 * @returns An unsubscribe function. Idempotent, and safe to use as an effect cleanup.
 */
export function subscribeToJob(
  jobId: UUID,
  handlers: JobSubscriptionHandlers,
  options: JobSubscriptionOptions = {},
): () => void {
  const url = apiUrl(ENDPOINTS.jobs.events(jobId));
  const stallTimeoutMs = options.stallTimeoutMs ?? JOB_STREAM_STALL_TIMEOUT_MS;

  let closed = false;
  let stallTimer: ReturnType<typeof setTimeout> | undefined;
  let teardown: () => void = () => undefined;

  const close = (): void => {
    if (closed) {
      return;
    }
    closed = true;
    if (stallTimer !== undefined) {
      clearTimeout(stallTimer);
      stallTimer = undefined;
    }
    teardown();
    handlers.onClose?.();
  };

  const fail = (error: JobStreamError): void => {
    if (closed) {
      return;
    }
    handlers.onError?.(error);
    close();
  };

  /** Restart the silence timer. Called on every byte, heartbeats included. */
  const touch = (): void => {
    if (closed) {
      return;
    }
    if (stallTimer !== undefined) {
      clearTimeout(stallTimer);
    }
    stallTimer = setTimeout(() => {
      fail({
        job_id: jobId,
        code: "stream_stalled",
        message: `No progress or heartbeat for ${Math.round(
          stallTimeoutMs / 1000,
        )}s; the connection was dropped.`,
      });
    }, stallTimeoutMs);
  };

  const dispatch = (frame: SseFrame): void => {
    if (closed) {
      return;
    }

    let payload: unknown;
    try {
      payload = JSON.parse(frame.data);
    } catch {
      // One malformed frame is not a reason to abandon a running analysis.
      handlers.onError?.({
        job_id: jobId,
        code: "stream_unparseable",
        message: "Received a job progress frame that was not valid JSON.",
      });
      return;
    }

    if (frame.name === "error") {
      const streamError = payload as JobStreamError;
      fail({
        job_id: streamError.job_id ?? jobId,
        code: streamError.code ?? "stream_error",
        message: streamError.message ?? "The job progress stream reported an error.",
      });
      return;
    }

    const event = payload as JobEvent;
    const name: JobStreamEventName = JOB_STREAM_EVENT_NAMES.includes(frame.name)
      ? (frame.name as JobStreamEventName)
      : "progress";

    handlers.onEvent?.(event, name);
    switch (name) {
      case "completed":
        handlers.onCompleted?.(event);
        close();
        break;
      case "failed":
        handlers.onFailed?.(event);
        close();
        break;
      case "cancelled":
        handlers.onCancelled?.(event);
        close();
        break;
      case "progress":
        handlers.onProgress?.(event);
        break;
    }
  };

  const startFetchStream = (token: string): void => {
    const controller = new AbortController();
    teardown = () => {
      controller.abort();
    };

    void (async () => {
      try {
        const response = await fetch(url, {
          method: "GET",
          headers: { Accept: "text/event-stream", Authorization: `Bearer ${token}` },
          cache: "no-store",
          credentials: "same-origin",
          signal: controller.signal,
        });

        if (!response.ok) {
          if (response.status === 401) {
            clearPersistedAuth();
            redirectToLogin();
          }
          fail({
            job_id: jobId,
            code: `http_${response.status}`,
            message: `The job progress stream returned HTTP ${response.status}.`,
          });
          return;
        }
        if (response.body === null) {
          fail({
            job_id: jobId,
            code: "stream_unsupported",
            message: "This browser cannot read a streaming response body.",
          });
          return;
        }

        touch();
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        // A CRLF can straddle two chunks; hold a trailing CR back so newline
        // normalisation never invents a frame boundary that was not sent.
        let carry = "";

        for (;;) {
          const { done, value } = await reader.read();
          if (done || closed) {
            break;
          }
          touch();

          buffer += carry + decoder.decode(value, { stream: true });
          carry = "";
          if (buffer.endsWith("\r")) {
            carry = "\r";
            buffer = buffer.slice(0, -1);
          }

          const parts = buffer.replace(/\r\n|\r/g, "\n").split("\n\n");
          buffer = parts.pop() ?? "";
          for (const part of parts) {
            const frame = parseSseFrame(part);
            if (frame !== undefined) {
              dispatch(frame);
            }
          }
        }

        // The server closes only after a terminal frame, which already called close().
        // Reaching here otherwise means the connection went away mid-analysis.
        if (!closed) {
          fail({
            job_id: jobId,
            code: "stream_closed",
            message: "The job progress stream closed before the job finished.",
          });
        }
      } catch (error) {
        if (controller.signal.aborted || closed) {
          return;
        }
        fail({
          job_id: jobId,
          code: "stream_transport_error",
          message: ApiRequestError.from(error).message,
        });
      }
    })();
  };

  const startEventSource = (): void => {
    if (typeof EventSource === "undefined") {
      fail({
        job_id: jobId,
        code: "unsupported",
        message: "This browser supports neither streaming fetch nor EventSource.",
      });
      return;
    }

    const source = new EventSource(url, { withCredentials: true });
    teardown = () => {
      source.close();
    };

    const onNamed = (event: Event): void => {
      touch();
      const data = sseEventData(event);
      if (data !== undefined) {
        dispatch({ name: event.type, data });
      }
    };

    source.addEventListener("open", () => {
      touch();
    });
    for (const name of JOB_STREAM_EVENT_NAMES) {
      source.addEventListener(name, onNamed);
    }
    source.addEventListener("message", onNamed);
    source.addEventListener("error", (event: Event) => {
      // Ambiguous by design: a server-sent `event: error` frame arrives here with a
      // payload, a transport failure without one.
      const data = sseEventData(event);
      if (data !== undefined) {
        touch();
        dispatch({ name: "error", data });
        return;
      }
      if (source.readyState === EventSource.CLOSED) {
        fail({
          job_id: jobId,
          code: "stream_disconnected",
          message: "The job progress stream disconnected.",
        });
      }
      // readyState === CONNECTING: the browser is reconnecting on its own. Let it.
    });
  };

  const token = getStoredToken();
  const canStreamWithFetch =
    typeof fetch === "function" &&
    typeof AbortController === "function" &&
    typeof TextDecoder === "function" &&
    typeof ReadableStream === "function";

  if (token !== null && canStreamWithFetch) {
    startFetchStream(token);
  } else {
    startEventSource();
  }

  return close;
}

export default api;
