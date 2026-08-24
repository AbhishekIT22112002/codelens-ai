/// <reference types="vite/client" />

/**
 * Environment variables exposed to the browser bundle.
 *
 * Every variable is optional: the app must run with an empty `.env` by falling
 * back to same-origin `/api/v1` (see `api/client.ts`).
 */
interface ImportMetaEnv {
  /** Absolute or relative base URL of the CodeLens API, e.g. `http://localhost:8000/api/v1`. */
  readonly VITE_API_URL?: string;
  /** GitHub App slug used to build the `https://github.com/apps/<slug>/installations/new` URL. */
  readonly VITE_GITHUB_APP_SLUG?: string;
  /** Display name of the product, shown in the shell and document title. */
  readonly VITE_APP_NAME?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
