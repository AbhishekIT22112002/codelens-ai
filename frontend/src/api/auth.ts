/**
 * Authentication — `app/api/v1/auth.py`.
 *
 * Four calls. {@link login} and {@link register} both answer with a {@link TokenResponse}
 * (bearer token plus the user), and both are exempt from the client's 401 handling: a 401
 * here is the answer to the form, not an expired session, so it must not clear storage or
 * bounce the browser to `/login`.
 *
 * `stores/authStore` owns what happens to the token afterwards — it persists
 * `access_token` under `AUTH_STORAGE_KEY` in the shape `api/client.ts` documents, and the
 * request interceptor picks it up from there on the next call.
 */

import { get, post } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
import type {
  LoginRequest,
  RegisterRequest,
  StatusMessage,
  TokenResponse,
  User,
} from "@/types";

/**
 * `POST /auth/register` — create a user and the organization that owns them.
 *
 * Answers 201 with a token, so registration signs the new user straight in. 409 means the
 * email is taken; 422 carries per-field errors in `ApiRequestError.fieldErrors` (the
 * password rule is at least 8 characters containing a letter and a digit).
 */
export async function register(body: RegisterRequest): Promise<TokenResponse> {
  return post<TokenResponse>(ENDPOINTS.auth.register, body);
}

/**
 * `POST /auth/login` — exchange email and password for a bearer token.
 *
 * A JSON body, not an OAuth2 form post. 401 means bad credentials; 403 means the account
 * is deactivated; 429 means the rate limiter tripped.
 */
export async function login(body: LoginRequest): Promise<TokenResponse> {
  return post<TokenResponse>(ENDPOINTS.auth.login, body);
}

/**
 * `POST /auth/logout`.
 *
 * Advisory: the access token is stateless and stays valid until it expires, so the client
 * must still clear its own state. Call it for the audit trail, then reset the store.
 */
export async function logout(): Promise<StatusMessage> {
  return post<StatusMessage>(ENDPOINTS.auth.logout);
}

/**
 * `GET /auth/me` — the authenticated user.
 *
 * The session probe on boot: a 401 here means the persisted token is dead, and the
 * response interceptor has already cleared it and redirected.
 */
export async function me(): Promise<User> {
  return get<User>(ENDPOINTS.auth.me);
}
