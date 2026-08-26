/**
 * Chrome state: the things that should survive a reload but do not belong to the server.
 *
 * Persisted under `"codelens-ui"` — the same key the pre-paint script in `index.html` looks
 * in for `state.theme`, so the correct palette is on `<html>` before the bundle even loads.
 * Keep the `theme` field name and its three values stable for that reason; the script's
 * other source is `THEME_STORAGE_KEY` (`"codelens-theme"`), which `hooks/useTheme.ts`
 * mirrors this value into. Writing goes through {@link resilientStorage}, so a browser with
 * site data blocked degrades to memory instead of throwing.
 *
 * `commandPaletteOpen` is deliberately **not** persisted: reopening the app with a modal
 * already up would be a small act of hostility.
 *
 * `lastRepositoryId` is what lets the dashboard and the command palette say "back to the
 * repository you were reading" — the GitHub PR is the primary surface, so a visit here is
 * usually a return to one investigation in progress.
 *
 * @example
 * const collapsed = useUiStore((state) => state.sidebarCollapsed);
 * const toggleSidebar = useUiStore((state) => state.toggleSidebar);
 */

import { create } from "zustand";
import { createJSONStorage, persist, type StateStorage } from "zustand/middleware";

import type { UUID } from "@/types";

/* ========================================================================== */
/* Storage                                                                    */
/* ========================================================================== */

/**
 * Where a persisted store writes, when `localStorage` cannot be trusted.
 *
 * Module-level so every store that falls back shares one map, which keeps behaviour
 * identical to the real thing for the lifetime of the page.
 */
const MEMORY_STORAGE: StateStorage = (() => {
  const entries = new Map<string, string>();
  return {
    getItem: (name) => entries.get(name) ?? null,
    setItem: (name, value) => {
      entries.set(name, value);
    },
    removeItem: (name) => {
      entries.delete(name);
    },
  };
})();

/** Wrap a real `Storage` so a throwing call degrades instead of propagating. */
function guarded(storage: Storage): StateStorage {
  return {
    getItem: (name) => {
      try {
        return storage.getItem(name);
      } catch {
        return null;
      }
    },
    setItem: (name, value) => {
      try {
        storage.setItem(name, value);
      } catch {
        // Quota exceeded, or storage revoked mid-session. A lost preference is a far
        // better outcome than an exception thrown out of a `set()` call.
      }
    },
    removeItem: (name) => {
      try {
        storage.removeItem(name);
      } catch {
        // Nothing sensible to do; the value is being discarded anyway.
      }
    },
  };
}

/**
 * `localStorage`, if this environment really has one, and an in-memory map otherwise.
 *
 * `api/client.ts` already guards every *read* of the persisted auth blob, because Safari in
 * private mode throws on access rather than returning `null`. Writes need the same
 * treatment, or the first `set()` after a preference change takes the whole app down with
 * it — `zustand/persist` does not catch for you. Two more environments hit this: a browser
 * configured to block site data, and jsdom, which exposes a `localStorage` object with no
 * methods on it at all — hence the shape check, and not only the try/catch.
 *
 * Exported so `authStore` — the only other persisted store — uses exactly this policy.
 */
export function resilientStorage(): StateStorage {
  const candidate: unknown =
    typeof globalThis === "undefined" ? undefined : globalThis.localStorage;
  if (
    typeof candidate === "object" &&
    candidate !== null &&
    typeof (candidate as Storage).getItem === "function" &&
    typeof (candidate as Storage).setItem === "function" &&
    typeof (candidate as Storage).removeItem === "function"
  ) {
    return guarded(candidate as Storage);
  }
  return MEMORY_STORAGE;
}

/** localStorage key. Also read by the FOUC script in `index.html`. */
export const UI_STORAGE_KEY = "codelens-ui";

/** Bumped only when the persisted shape changes incompatibly. */
export const UI_PERSIST_VERSION = 1;

/**
 * Theme *preference*, which is not the same thing as the theme in effect:
 * `"system"` resolves through `matchMedia` at render time. See `hooks/useTheme.ts`.
 */
export type ThemePreference = "light" | "dark" | "system";

/** The three preference values, in the order the theme menu lists them. */
export const THEME_PREFERENCES: readonly ThemePreference[] = ["light", "dark", "system"];

/** Dark is primary: this is a tool for reading code, usually next to an editor. */
export const DEFAULT_THEME: ThemePreference = "dark";

export interface UiState {
  /** Sidebar reduced to the icon rail. */
  sidebarCollapsed: boolean;
  /** Requested theme; `"system"` follows the OS. */
  theme: ThemePreference;
  /** Whether the ⌘K palette is showing. Not persisted. */
  commandPaletteOpen: boolean;
  /** Most recently opened repository, for "resume where I was" affordances. */
  lastRepositoryId: UUID | null;

  setSidebarCollapsed: (collapsed: boolean) => void;
  toggleSidebar: () => void;
  setTheme: (theme: ThemePreference) => void;
  setCommandPaletteOpen: (open: boolean) => void;
  toggleCommandPalette: () => void;
  setLastRepositoryId: (repositoryId: UUID | null) => void;
}

/** Exactly the keys written to storage. */
export interface PersistedUiState {
  sidebarCollapsed: boolean;
  theme: ThemePreference;
  lastRepositoryId: UUID | null;
}

export const useUiStore = create<UiState>()(
  persist(
    (set) => ({
      sidebarCollapsed: false,
      theme: DEFAULT_THEME,
      commandPaletteOpen: false,
      lastRepositoryId: null,

      setSidebarCollapsed: (collapsed) => {
        set({ sidebarCollapsed: collapsed });
      },

      toggleSidebar: () => {
        set((state) => ({ sidebarCollapsed: !state.sidebarCollapsed }));
      },

      setTheme: (theme) => {
        set({ theme });
      },

      setCommandPaletteOpen: (open) => {
        set({ commandPaletteOpen: open });
      },

      toggleCommandPalette: () => {
        set((state) => ({ commandPaletteOpen: !state.commandPaletteOpen }));
      },

      setLastRepositoryId: (repositoryId) => {
        set({ lastRepositoryId: repositoryId });
      },
    }),
    {
      name: UI_STORAGE_KEY,
      version: UI_PERSIST_VERSION,
      storage: createJSONStorage(resilientStorage),
      partialize: (state): PersistedUiState => ({
        sidebarCollapsed: state.sidebarCollapsed,
        theme: state.theme,
        lastRepositoryId: state.lastRepositoryId,
      }),
    },
  ),
);

/* ========================================================================== */
/* Selectors                                                                  */
/* ========================================================================== */
//
// One value per hook — see the note in `authStore.ts` about object-returning selectors.

/** The requested theme, before `"system"` is resolved. */
export function useThemePreference(): ThemePreference {
  return useUiStore((state) => state.theme);
}

/** Whether the sidebar is showing as an icon rail. */
export function useSidebarCollapsed(): boolean {
  return useUiStore((state) => state.sidebarCollapsed);
}

/** The repository the user was last reading, if any. */
export function useLastRepositoryId(): UUID | null {
  return useUiStore((state) => state.lastRepositoryId);
}

/** Read the state outside React. */
export function getUiState(): UiState {
  return useUiStore.getState();
}

export default useUiStore;
