/**
 * Session state, and the three calls that change it.
 *
 * ## Where the session actually lives
 *
 * In `localStorage`, under `AUTH_STORAGE_KEY`, in the shape `api/client.ts` documents:
 * `{ state: { token, user, isAuthenticated }, version }`. That is the *only* contract — the
 * axios request interceptor reads the token from there on every call, and it survives a
 * reload, so nothing in React owns it.
 *
 * This module therefore reads it through `useSyncExternalStore` rather than keeping a copy:
 * one source of truth, correct after a reload, and correct in a second tab where a sign-out
 * fires a `storage` event. It writes the envelope `zustand/middleware`'s `persist` produces,
 * so a `stores/authStore` using `persist` with the same key interoperates with these hooks
 * in both directions — read `AUTH_STORAGE_KEY`, `PersistedAuthState` and
 * `readPersistedAuth` from `@/api` rather than re-deriving the shape.
 *
 * ## `/auth/me` is the probe, not the source
 *
 * The persisted `user` renders the shell immediately on reload; {@link useCurrentUser}
 * confirms it against the server and replaces it. A 401 there means the token is dead — the
 * response interceptor has already cleared storage and redirected to `/login`, so there is
 * nothing for this layer to do about it.
 */

import * as React from "react";
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { auth } from "@/api";
import {
  AUTH_STORAGE_KEY,
  clearPersistedAuth,
  readPersistedAuth,
  type ApiRequestError,
  type PersistedAuthState,
} from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import { toast } from "@/components/ui/toast";
import type { LoginRequest, RegisterRequest, StatusMessage, TokenResponse, User } from "@/types";

/* ========================================================================== */
/* The persisted-session store                                                */
/* ========================================================================== */

/** The signed-out state. Frozen and shared so `getSnapshot` can return it repeatedly. */
const SIGNED_OUT: PersistedAuthState = Object.freeze({
  token: null,
  user: null,
  isAuthenticated: false,
});

/** Subscribers in this tab, notified after a local write (a `storage` event is not fired). */
const listeners = new Set<() => void>();

/**
 * `getSnapshot` must return a referentially stable value or React re-renders forever, so the
 * parsed state is cached against the raw string it was parsed from.
 */
let cachedRaw: string | null = null;
let cachedState: PersistedAuthState = SIGNED_OUT;

function readRaw(): string | null {
  if (typeof localStorage === "undefined") {
    return null;
  }
  try {
    return localStorage.getItem(AUTH_STORAGE_KEY);
  } catch {
    // Safari in private mode throws on access rather than returning null.
    return null;
  }
}

function getSnapshot(): PersistedAuthState {
  const raw = readRaw();
  if (raw !== cachedRaw) {
    cachedRaw = raw;
    cachedState = readPersistedAuth() ?? SIGNED_OUT;
  }
  return cachedState;
}

function getServerSnapshot(): PersistedAuthState {
  return SIGNED_OUT;
}

function subscribe(onStoreChange: () => void): () => void {
  listeners.add(onStoreChange);

  // Another tab signing in or out writes the same key and fires `storage` here.
  const onStorage = (event: StorageEvent): void => {
    if (event.key === null || event.key === AUTH_STORAGE_KEY) {
      onStoreChange();
    }
  };
  if (typeof window !== "undefined") {
    window.addEventListener("storage", onStorage);
  }

  return () => {
    listeners.delete(onStoreChange);
    if (typeof window !== "undefined") {
      window.removeEventListener("storage", onStorage);
    }
  };
}

function notify(): void {
  for (const listener of listeners) {
    listener();
  }
}

/**
 * Persist a session in the envelope `zustand/middleware`'s `persist` writes.
 *
 * Exported so a `stores/authStore` (or a test) can seed the same storage slot without
 * re-deriving the shape. Passing `null` signs out.
 */
export function persistSession(session: { token: string; user: User } | null): void {
  const state: PersistedAuthState =
    session === null
      ? SIGNED_OUT
      : { token: session.token, user: session.user, isAuthenticated: true };

  if (typeof localStorage !== "undefined") {
    try {
      if (session === null) {
        clearPersistedAuth();
      } else {
        localStorage.setItem(AUTH_STORAGE_KEY, JSON.stringify({ state, version: 0 }));
      }
    } catch {
      // A full or blocked storage quota must not break sign-in: the in-memory snapshot
      // below still carries the session for the life of this page.
    }
  }

  // Update the cache directly so a caller that writes and immediately reads is consistent
  // even when `localStorage` is unavailable.
  cachedRaw = readRaw();
  cachedState = state;
  notify();
}

/* ========================================================================== */
/* Reads                                                                      */
/* ========================================================================== */

/**
 * The persisted session, without any network call.
 *
 * Synchronous and available on the very first render, which is what a route guard needs:
 * redirecting to `/login` must not wait for `/auth/me`.
 */
export function usePersistedSession(): PersistedAuthState {
  return React.useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
}

/**
 * `GET /auth/me` — the authenticated user.
 *
 * Idle while signed out. Never retried: a 401 has already cleared the session and redirected,
 * and a second attempt would only race that redirect.
 */
export function useCurrentUser(
  options: { enabled?: boolean } = {},
): UseQueryResult<User, ApiRequestError> {
  const session = usePersistedSession();

  return useQuery({
    queryKey: queryKeys.auth.me,
    queryFn: () => auth.me(),
    enabled: session.token !== null && (options.enabled ?? true),
    // `placeholderData`, not `initialData`: the persisted copy renders the shell instantly,
    // but it must not be written into the cache as if it were fresh — that would satisfy
    // `staleTime` and skip the very request that confirms the token still works.
    placeholderData: session.user ?? undefined,
    staleTime: 5 * 60_000,
    retry: false,
    meta: { silenceError: true },
  });
}

/** What {@link useAuth} returns. */
export interface UseAuthResult {
  /** The signed-in user: the server's copy once it lands, the persisted one before that. */
  user: User | null;
  /** A token is present. True before `/auth/me` has confirmed it. */
  isAuthenticated: boolean;
  /** The raw bearer token. Needed only by code that bypasses the axios instance. */
  token: string | null;
  /** The session probe is in flight and there is no user to show yet. */
  isLoading: boolean;
  /** The probe failed — typically a dead token mid-redirect. */
  error: ApiRequestError | null;
}

/**
 * The one hook a layout or route guard needs.
 *
 * @example
 * const { isAuthenticated, isLoading } = useAuth();
 * if (isLoading) return <LoadingState variant="page" />;
 * if (!isAuthenticated) return <Navigate to="/login" replace />;
 */
export function useAuth(): UseAuthResult {
  const session = usePersistedSession();
  const me = useCurrentUser();

  return {
    user: me.data ?? session.user,
    isAuthenticated: session.token !== null,
    token: session.token,
    isLoading: me.isLoading && session.user === null,
    error: me.error,
  };
}

/* ========================================================================== */
/* Mutations                                                                  */
/* ========================================================================== */

/** Per-call overrides accepted by the auth mutation hooks. */
export interface AuthMutationOptions<TData, TVariables> {
  /** Runs after the session has been persisted and the cache updated — navigate here. */
  onSuccess?: (data: TData, variables: TVariables) => void;
  /** Replace the success toast text, or pass `null` to stay silent. */
  successMessage?: string | null;
}

/** Persist the token, seed `/auth/me`, and drop whatever the previous session cached. */
function adoptSession(queryClient: QueryClient, response: TokenResponse): void {
  // Order matters: drop the previous tenant's data *before* the new token can be used to
  // refetch, so no query resolves against a cache belonging to someone else.
  //
  // `removeQueries()` rather than `clear()`: the latter also empties the mutation cache,
  // which would destroy the very login mutation running this callback.
  queryClient.removeQueries();
  persistSession({ token: response.access_token, user: response.user });
  queryClient.setQueryData(queryKeys.auth.me, response.user);
}

/**
 * `POST /auth/login` — exchange email and password for a bearer token.
 *
 * A JSON body, not an OAuth2 form post. 401 means bad credentials (and is *not* treated as
 * an expired session: the client exempts this path from the redirect), 403 that the account
 * is deactivated, 429 that the rate limiter tripped.
 */
export function useLogin(
  options: AuthMutationOptions<TokenResponse, LoginRequest> = {},
): UseMutationResult<TokenResponse, ApiRequestError, LoginRequest> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (variables: LoginRequest) => auth.login(variables),
    // The form renders the failure inline next to the fields; a toast would duplicate it.
    meta: { silenceError: true },
    onSuccess: (response, variables) => {
      adoptSession(queryClient, response);

      const message =
        options.successMessage ?? `Signed in as ${response.user.full_name ?? response.user.email}.`;
      if (message !== null) {
        toast.success(message);
      }
      options.onSuccess?.(response, variables);
    },
  });
}

/**
 * `POST /auth/register` — create a user and the organization that owns them.
 *
 * Answers 201 with a token, so registering signs the new user straight in. 409 means the
 * email is taken; 422 carries per-field errors in `error.fieldErrors` (the password rule is
 * at least 8 characters containing a letter and a digit).
 */
export function useRegister(
  options: AuthMutationOptions<TokenResponse, RegisterRequest> = {},
): UseMutationResult<TokenResponse, ApiRequestError, RegisterRequest> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (variables: RegisterRequest) => auth.register(variables),
    // Same reasoning as `useLogin`: 409 and 422 belong on the fields, not in a toast.
    meta: { silenceError: true },
    onSuccess: (response, variables) => {
      adoptSession(queryClient, response);

      const message = options.successMessage ?? "Account created.";
      if (message !== null) {
        toast.success(message, { description: "Connect a repository to get started." });
      }
      options.onSuccess?.(response, variables);
    },
  });
}

/**
 * `POST /auth/logout`.
 *
 * Advisory server-side: the access token is stateless and stays valid until it expires, so
 * the client must clear its own state regardless. **This mutation therefore signs out even
 * when the request fails** — a network error must not trap someone in a session they asked
 * to leave.
 */
export function useLogout(
  options: AuthMutationOptions<StatusMessage | null, void> = {},
): UseMutationResult<StatusMessage | null, ApiRequestError, void> {
  const queryClient = useQueryClient();

  const signOut = (): void => {
    persistSession(null);
    // Everything cached belonged to that session. Queries only — see `adoptSession`.
    queryClient.removeQueries();
  };

  return useMutation({
    mutationFn: async (): Promise<StatusMessage | null> => {
      try {
        return await auth.logout();
      } catch {
        // Swallowed deliberately: the audit-trail call is best-effort, and `onSuccess`
        // below is what the user actually asked for.
        return null;
      }
    },
    onSuccess: (data) => {
      signOut();
      const message = options.successMessage ?? "Signed out.";
      if (message !== null) {
        toast.success(message);
      }
      options.onSuccess?.(data, undefined);
    },
  });
}
