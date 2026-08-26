/**
 * Code-explorer view state: the pane geometry and the shape of the tree.
 *
 * ## What lives here, and what deliberately does not
 *
 * Only **view state** — the two pane widths, whether a side pane is showing, which folders
 * are open, the filter box's text, and the last file that was read. The file tree, the file
 * source and every symbol stay in TanStack Query, keyed by repository and path, because they
 * are server data with a cache policy (`useFileTree`, `useFileContent`, `useSymbol`) and
 * duplicating them here would give two places to be stale.
 *
 * The *selection* is not here either: which file, line and symbol are open belongs to the
 * URL (`?path=&line=&symbol=`, the contract `codeExplorerPath` in
 * `components/layout/CommandPalette.tsx` builds). That is what makes "look at this function"
 * a link a reviewer can paste into a pull request, which is the whole point of the surface.
 *
 * ## What is persisted
 *
 * Pane widths, pane visibility and `lastPath` — the things a returning reader would
 * otherwise have to set up again on every visit. The open-folder set and the filter text are
 * session-only: a deep link needs the folders along *its* path opened, not the ones that
 * happened to be open yesterday, and a stale filter would hide the file the link points at.
 *
 * Writes go through the same {@link resilientStorage} policy as `uiStore`, so a browser with
 * site data blocked degrades to memory rather than throwing out of a `set()`.
 *
 * @example
 * const treeWidth = useExplorerStore((state) => state.treeWidth);
 * const setTreeWidth = useExplorerStore((state) => state.setTreeWidth);
 */

import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

import { resilientStorage } from "@/stores/uiStore";

/* ========================================================================== */
/* Geometry                                                                   */
/* ========================================================================== */

/** localStorage key for the persisted slice. */
export const EXPLORER_STORAGE_KEY = "codelens-explorer";

/** Bumped only when the persisted shape changes incompatibly. */
export const EXPLORER_PERSIST_VERSION = 1;

/** File-tree pane: default, and the range a drag handle may reach. */
export const TREE_WIDTH = { min: 180, default: 288, max: 560 } as const;

/** Symbol pane: default, and the range a drag handle may reach. */
export const PANEL_WIDTH = { min: 240, default: 344, max: 640 } as const;

/**
 * Viewport width below which both side panes collapse.
 *
 * Tailwind's `lg`. Three panes need roughly 180 + 480 + 240 px of usable width before the
 * editor becomes too narrow to read an 80-column line, and that is the same place the shell
 * swaps its sidebar for a sheet.
 */
export const EXPLORER_COLLAPSE_WIDTH = 1024;

/** Clamp a dragged width into a pane's allowed range. */
export function clampWidth(
  value: number,
  bounds: { readonly min: number; readonly max: number },
): number {
  if (!Number.isFinite(value)) {
    return bounds.min;
  }
  return Math.min(bounds.max, Math.max(bounds.min, Math.round(value)));
}

/* ========================================================================== */
/* Directory paths                                                            */
/* ========================================================================== */

/**
 * Every directory prefix of a repository-relative path, outermost first.
 *
 * `"backend/app/api/v1/graph.py"` -> `["backend", "backend/app", "backend/app/api",
 * "backend/app/api/v1"]`. Used to open the folders a deep link points *through*, not just
 * the one it points at.
 */
export function ancestorDirectories(path: string): string[] {
  const segments = path.split("/").filter((segment) => segment !== "");
  // The last segment is the file (or the directory itself); its own path is not an ancestor.
  segments.pop();
  const result: string[] = [];
  let prefix = "";
  for (const segment of segments) {
    prefix = prefix === "" ? segment : `${prefix}/${segment}`;
    result.push(prefix);
  }
  return result;
}

/* ========================================================================== */
/* Store                                                                      */
/* ========================================================================== */

export interface ExplorerState {
  /** File-tree pane width in px. */
  treeWidth: number;
  /** Symbol pane width in px. */
  panelWidth: number;
  /** Whether the file tree shows at all (desktop only; below `lg` it is always a sheet). */
  treeVisible: boolean;
  /** Whether the symbol pane shows at all. */
  panelVisible: boolean;
  /** Last file opened in this repository, so a bare `/code` visit resumes reading. */
  lastPath: string | null;
  /** Open directories, by repository-relative path. Session-only. */
  expandedDirs: ReadonlySet<string>;
  /** The tree's filter box. Session-only. */
  filter: string;

  setTreeWidth: (width: number) => void;
  setPanelWidth: (width: number) => void;
  /** Put both panes back to their defaults — the escape hatch from a bad drag. */
  resetWidths: () => void;
  setTreeVisible: (visible: boolean) => void;
  toggleTree: () => void;
  setPanelVisible: (visible: boolean) => void;
  togglePanel: () => void;
  setLastPath: (path: string | null) => void;

  setFilter: (filter: string) => void;
  /** Flip one directory open or shut. */
  toggleDir: (path: string) => void;
  /** Open one directory, leaving the rest alone. */
  expandDir: (path: string) => void;
  /** Open every directory on the way to `path`, so a deep link reveals its file. */
  revealPath: (path: string) => void;
  /** Replace the whole open set — what a filter match does in one go. */
  setExpandedDirs: (paths: Iterable<string>) => void;
  collapseAll: () => void;
}

/** Exactly the keys written to storage. */
export interface PersistedExplorerState {
  treeWidth: number;
  panelWidth: number;
  treeVisible: boolean;
  panelVisible: boolean;
  lastPath: string | null;
}

const EMPTY_DIRS: ReadonlySet<string> = new Set<string>();

export const useExplorerStore = create<ExplorerState>()(
  persist(
    (set) => ({
      treeWidth: TREE_WIDTH.default,
      panelWidth: PANEL_WIDTH.default,
      treeVisible: true,
      panelVisible: true,
      lastPath: null,
      expandedDirs: EMPTY_DIRS,
      filter: "",

      setTreeWidth: (width) => {
        set({ treeWidth: clampWidth(width, TREE_WIDTH) });
      },

      setPanelWidth: (width) => {
        set({ panelWidth: clampWidth(width, PANEL_WIDTH) });
      },

      resetWidths: () => {
        set({ treeWidth: TREE_WIDTH.default, panelWidth: PANEL_WIDTH.default });
      },

      setTreeVisible: (visible) => {
        set({ treeVisible: visible });
      },

      toggleTree: () => {
        set((state) => ({ treeVisible: !state.treeVisible }));
      },

      setPanelVisible: (visible) => {
        set({ panelVisible: visible });
      },

      togglePanel: () => {
        set((state) => ({ panelVisible: !state.panelVisible }));
      },

      setLastPath: (path) => {
        set({ lastPath: path });
      },

      setFilter: (filter) => {
        set({ filter });
      },

      toggleDir: (path) => {
        set((state) => {
          const next = new Set(state.expandedDirs);
          if (next.has(path)) {
            next.delete(path);
          } else {
            next.add(path);
          }
          return { expandedDirs: next };
        });
      },

      expandDir: (path) => {
        set((state) => {
          if (state.expandedDirs.has(path)) {
            return state;
          }
          const next = new Set(state.expandedDirs);
          next.add(path);
          return { expandedDirs: next };
        });
      },

      revealPath: (path) => {
        set((state) => {
          const ancestors = ancestorDirectories(path);
          if (ancestors.every((directory) => state.expandedDirs.has(directory))) {
            // Already open: returning the same state keeps subscribers from re-rendering,
            // which matters because this runs from an effect on every URL change.
            return state;
          }
          const next = new Set(state.expandedDirs);
          for (const directory of ancestors) {
            next.add(directory);
          }
          return { expandedDirs: next };
        });
      },

      setExpandedDirs: (paths) => {
        set({ expandedDirs: new Set(paths) });
      },

      collapseAll: () => {
        set({ expandedDirs: EMPTY_DIRS });
      },
    }),
    {
      name: EXPLORER_STORAGE_KEY,
      version: EXPLORER_PERSIST_VERSION,
      storage: createJSONStorage(resilientStorage),
      partialize: (state): PersistedExplorerState => ({
        treeWidth: state.treeWidth,
        panelWidth: state.panelWidth,
        treeVisible: state.treeVisible,
        panelVisible: state.panelVisible,
        lastPath: state.lastPath,
      }),
      // A hand-edited or truncated blob must not be able to jam a pane off-screen.
      merge: (persisted, current) => {
        const stored = (persisted ?? {}) as Partial<PersistedExplorerState>;
        return {
          ...current,
          treeWidth: clampWidth(stored.treeWidth ?? current.treeWidth, TREE_WIDTH),
          panelWidth: clampWidth(stored.panelWidth ?? current.panelWidth, PANEL_WIDTH),
          treeVisible: stored.treeVisible ?? current.treeVisible,
          panelVisible: stored.panelVisible ?? current.panelVisible,
          lastPath: typeof stored.lastPath === "string" ? stored.lastPath : null,
        };
      },
    },
  ),
);

/* ========================================================================== */
/* Selectors                                                                  */
/* ========================================================================== */
//
// One value per hook, matching the convention in `uiStore.ts`: an object-returning selector
// allocates a fresh object every render and defeats zustand's reference equality check.

/** File-tree pane width in px. */
export function useTreeWidth(): number {
  return useExplorerStore((state) => state.treeWidth);
}

/** Symbol pane width in px. */
export function usePanelWidth(): number {
  return useExplorerStore((state) => state.panelWidth);
}

/** The open-directory set. */
export function useExpandedDirs(): ReadonlySet<string> {
  return useExplorerStore((state) => state.expandedDirs);
}

/** The tree's filter text. */
export function useTreeFilter(): string {
  return useExplorerStore((state) => state.filter);
}

/** Read the state outside React (an effect that must not re-subscribe, a drag handler). */
export function getExplorerState(): ExplorerState {
  return useExplorerStore.getState();
}

export default useExplorerStore;
