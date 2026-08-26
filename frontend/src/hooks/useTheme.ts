/**
 * The theme: preference in, `class="dark"` out.
 *
 * Three things have to agree about the palette, and this hook is what keeps them in step:
 *
 * 1. **`<html>`** carries `class="dark"` (Tailwind's `darkMode: "class"` selector), plus
 *    `data-theme` and `style.color-scheme` so native widgets — scrollbars, form controls,
 *    the caret — match the surface they sit on.
 * 2. **`uiStore.theme`** holds the *preference*, persisted under `"codelens-ui"`.
 * 3. **`localStorage["codelens-theme"]`** holds the same value as a bare string, because
 *    the pre-paint script in `index.html` reads it before any JavaScript module is
 *    evaluated. Writing both keys is what makes a reload land on the right palette with no
 *    flash of the wrong one.
 *
 * `"system"` is resolved through `matchMedia("(prefers-color-scheme: light)")` — the exact
 * query the FOUC script uses, so the two never disagree — and re-resolves live when the OS
 * setting changes mid-session.
 *
 * Safe to call from more than one component: applying the class is idempotent, and the
 * media-query subscription is shared through `useSyncExternalStore`.
 *
 * @example
 * const { resolvedTheme, setTheme, toggleTheme } = useTheme();
 */

import * as React from "react";

import { THEME_STORAGE_KEY } from "@/lib/constants";
import { DEFAULT_THEME, useUiStore, type ThemePreference } from "@/stores/uiStore";

/** The palette actually in effect. `"system"` has already been resolved away. */
export type ResolvedTheme = "light" | "dark";

/** What {@link useTheme} returns. */
export interface UseThemeResult {
  /** The stored preference, `"system"` included. */
  theme: ThemePreference;
  /** The palette on `<html>` right now. */
  resolvedTheme: ResolvedTheme;
  /** What the OS currently asks for, whether or not the preference follows it. */
  systemTheme: ResolvedTheme;
  /** Set the preference. Applied synchronously in an effect. */
  setTheme: (theme: ThemePreference) => void;
  /**
   * Flip between light and dark.
   *
   * Resolves `"system"` first and then commits the opposite as an *explicit* preference:
   * a toggle whose result depended on an invisible OS setting would be a coin flip.
   */
  toggleTheme: () => void;
}

/** The media query. Kept in one place so it matches `index.html` exactly. */
const LIGHT_QUERY = "(prefers-color-scheme: light)";

function canMatchMedia(): boolean {
  return typeof window !== "undefined" && typeof window.matchMedia === "function";
}

/**
 * What the OS asks for.
 *
 * Falls back to dark when `matchMedia` is unavailable, matching the FOUC script's default
 * and the product's dark-first stance.
 */
function readSystemTheme(): ResolvedTheme {
  if (!canMatchMedia()) {
    return DEFAULT_THEME === "light" ? "light" : "dark";
  }
  return window.matchMedia(LIGHT_QUERY).matches ? "light" : "dark";
}

/** `useSyncExternalStore` subscriber for OS theme changes. */
function subscribeToSystemTheme(onStoreChange: () => void): () => void {
  if (!canMatchMedia()) {
    return () => undefined;
  }
  const query = window.matchMedia(LIGHT_QUERY);
  query.addEventListener("change", onStoreChange);
  return () => {
    query.removeEventListener("change", onStoreChange);
  };
}

/** Server snapshot — no `window`, so use the dark-first default. */
function readServerSystemTheme(): ResolvedTheme {
  return "dark";
}

/** Resolve a preference against the OS setting. */
export function resolveTheme(
  preference: ThemePreference,
  systemTheme: ResolvedTheme,
): ResolvedTheme {
  return preference === "system" ? systemTheme : preference;
}

/**
 * Put the palette on the document.
 *
 * Exported so a test (or a future pre-render step) can apply a theme without mounting a
 * component.
 */
export function applyTheme(resolved: ResolvedTheme): void {
  if (typeof document === "undefined") {
    return;
  }
  const root = document.documentElement;
  root.classList.toggle("dark", resolved === "dark");
  root.setAttribute("data-theme", resolved);
  root.style.colorScheme = resolved;
}

/** Mirror the preference into the key the pre-paint script reads first. */
function persistThemeHint(preference: ThemePreference): void {
  if (typeof localStorage === "undefined") {
    return;
  }
  try {
    localStorage.setItem(THEME_STORAGE_KEY, preference);
  } catch {
    // Private-mode Safari throws on write. The uiStore copy is still authoritative;
    // the only cost is a possible flash of the default palette on the next reload.
  }
}

export function useTheme(): UseThemeResult {
  const theme = useUiStore((state) => state.theme);
  const setStoredTheme = useUiStore((state) => state.setTheme);

  const systemTheme = React.useSyncExternalStore(
    subscribeToSystemTheme,
    readSystemTheme,
    readServerSystemTheme,
  );

  const resolvedTheme = resolveTheme(theme, systemTheme);

  React.useEffect(() => {
    applyTheme(resolvedTheme);
  }, [resolvedTheme]);

  React.useEffect(() => {
    persistThemeHint(theme);
  }, [theme]);

  const toggleTheme = React.useCallback(() => {
    setStoredTheme(resolvedTheme === "dark" ? "light" : "dark");
  }, [resolvedTheme, setStoredTheme]);

  return {
    theme,
    resolvedTheme,
    systemTheme,
    setTheme: setStoredTheme,
    toggleTheme,
  };
}

export default useTheme;
