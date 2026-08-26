/**
 * Session state — the bearer token and the signed-in user.
 *
 * ## The storage contract is shared with the API client
 *
 * `api/client.ts` reads the token straight out of `localStorage` instead of importing this
 * module, because this module imports the API layer and the cycle would leave one of them
 * half-initialised at module-evaluation time. That makes the *persisted shape* a real
 * interface between the two files, so this store's state extends
 * {@link PersistedAuthState} — the compiler now fails if the two ever drift.
 *
 * Key: {@link AUTH_STORAGE_KEY} (`"codelens-auth"`). Value: the envelope
 * `zustand/middleware`'s `persist` writes, `{"state": {token, user, isAuthenticated},
 * "version": 1}` — JSON in `localStorage`, which is exactly what `readPersistedAuth()`
 * parses. The storage adapter is `resilientStorage` from `uiStore` rather than the
 * middleware default, so a browser that blocks site data loses the session on reload
 * instead of throwing out of the first `set()`.
 *
 * Hydration is synchronous (localStorage is a sync store), so `isAuthenticated` is already
 * correct on the very first render — a reload of a signed-in session never flashes the
 * login page.
 *
 * ## What this store does not do
 *
 * It holds state and nothing else: no HTTP, no redirects. Signing in is
 * `api.auth.login()` followed by `login(token, user)`; signing out is
 * `api.auth.logout()` (advisory — the token is stateless) followed by `logout()` plus a
 * `queryClient.clear()` at the call site, because the cached data belongs to the session
 * that is ending.
 *
 * A 401 on any other call is handled one layer down: the response interceptor clears the
 * persisted blob and hard-navigates to `/login`, which discards this store with the page.
 *
 * @example
 * // Read
 * const user = useCurrentUser();
 * const isAuthenticated = useIsAuthenticated();
 *
 * // Write — select the action, never a fresh object, or zustand v5 re-renders forever.
 * const login = useAuthStore((state) => state.login);
 *
 * // Imperatively, outside React
 * getAuthState().token;
 */

import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

import { AUTH_STORAGE_KEY, type PersistedAuthState } from "@/api/client";
import { resilientStorage } from "@/stores/uiStore";
import type { TokenResponse, User } from "@/types";

/** Bumped only when the persisted shape changes incompatibly. */
export const AUTH_PERSIST_VERSION = 1;

/**
 * The store's full state.
 *
 * Extends {@link PersistedAuthState} so `token` / `user` / `isAuthenticated` cannot drift
 * from what `api/client.ts` expects to find in `localStorage`.
 */
export interface AuthState extends PersistedAuthState {
  /**
   * Record a successful sign-in.
   *
   * @param token - Raw JWT from `TokenResponse.access_token`.
   * @param user - The authenticated user from the same response.
   */
  login: (token: string, user: User) => void;

  /** Record a sign-in straight from a `POST /auth/login` or `/auth/register` response. */
  loginWithToken: (response: TokenResponse) => void;

  /** Drop the session. Idempotent; safe to call when already signed out. */
  logout: () => void;

  /**
   * Replace the cached user without touching the token.
   *
   * Called after `GET /auth/me` so a reload picks up a changed name, avatar or role.
   */
  setUser: (user: User | null) => void;

  /** Replace the token in place, e.g. after a refresh. Clears the session when `null`. */
  setToken: (token: string | null) => void;
}

/** The signed-out state. Also what `logout()` resets to. */
const SIGNED_OUT: PersistedAuthState = {
  token: null,
  user: null,
  isAuthenticated: false,
};

export const useAuthStore = create<AuthState>()(
  persist(
    (set) => ({
      ...SIGNED_OUT,

      login: (token, user) => {
        set({ token, user, isAuthenticated: token !== "" });
      },

      loginWithToken: (response) => {
        set({
          token: response.access_token,
          user: response.user,
          isAuthenticated: response.access_token !== "",
        });
      },

      logout: () => {
        set({ ...SIGNED_OUT });
      },

      setUser: (user) => {
        set({ user });
      },

      setToken: (token) => {
        set(token === null || token === "" ? { ...SIGNED_OUT } : { token, isAuthenticated: true });
      },
    }),
    {
      name: AUTH_STORAGE_KEY,
      version: AUTH_PERSIST_VERSION,
      // Same policy as `uiStore`: JSON in `localStorage` when it works, memory when it
      // does not. The encoding is unchanged, so `readPersistedAuth()` still parses it.
      storage: createJSONStorage(resilientStorage),
      // Only the three durable keys; the actions are re-created on every boot.
      partialize: (state) => ({
        token: state.token,
        user: state.user,
        isAuthenticated: state.isAuthenticated,
      }),
    },
  ),
);

/* ========================================================================== */
/* Selectors                                                                  */
/* ========================================================================== */
//
// One value per hook. A selector that builds an object (`(s) => ({ a, b })`) returns a new
// reference on every call, which in zustand v5 makes `useSyncExternalStore` believe the
// snapshot changed and re-render without end. Select the fields you need separately.

/** Whether a token is held. Drives `<RequireAuth>`. */
export function useIsAuthenticated(): boolean {
  return useAuthStore((state) => state.isAuthenticated);
}

/** The signed-in user, or `null` before the first sign-in. */
export function useCurrentUser(): User | null {
  return useAuthStore((state) => state.user);
}

/** The raw bearer token. Prefer letting `api/client.ts` attach it for you. */
export function useAuthToken(): string | null {
  return useAuthStore((state) => state.token);
}

/** Read the state outside React (event handlers, interceptors, tests). */
export function getAuthState(): AuthState {
  return useAuthStore.getState();
}

export default useAuthStore;
