/* eslint-disable react-refresh/only-export-components -- `buildFileTree` is exported beside
   the component so the tree-shaping rules can be unit-tested and reused (the impact page
   groups rows by directory with the same normalisation) without mounting a tree. */
/**
 * The repository's files, as a keyboard-navigable tree.
 *
 * ## One request, no lazy loading
 *
 * `GET /repositories/{id}/files` returns the whole tree of the latest indexed version in one
 * response (see `useFileTree`, which raises the staleness window to five minutes because a
 * file tree only changes when a commit is indexed). That is deliberate: it lets the filter
 * box match across the entire repository with no round trip, which is what makes the box
 * worth having. So "lazy" here means *lazy rendering*, not lazy fetching — only the rows
 * inside open folders are flattened and painted, so a 20 000-file repository renders the
 * dozen rows the reader actually opened.
 *
 * There is no virtualiser: no windowing dependency is available, and with folder-on-demand
 * expansion the visible row count is bounded by what the reader opened rather than by the
 * repository size. The one case that can blow past that is a broad filter, so filter matches
 * are capped ({@link MAX_FILTER_MATCHES}) and the cap is stated rather than silently applied.
 *
 * ## Shape tolerance
 *
 * The API nests — directories carry `children`. {@link buildFileTree} nonetheless rebuilds
 * the hierarchy from `path`, walking whatever nesting it is given and synthesising any
 * directory node that is missing. That makes the component correct for a nested response, a
 * flat `FileTreeNode[]` of files only, and a partial mixture, which matters because the
 * cheapest possible server-side change here is to stop nesting.
 *
 * ## Keyboard model
 *
 * ARIA tree with a roving tabindex: the tree is one tab stop, and Up/Down move the active
 * row, Right opens a folder (then descends), Left closes it (then ascends to the parent),
 * Home/End jump to the ends, Enter/Space activate. Activating a file opens it; activating a
 * folder toggles it.
 */

import { FileQuestion, FolderTree, ListCollapse, X } from "lucide-react";
import * as React from "react";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import {
  FileTreeNodeRow,
  isTestPath,
  type FileTreeRow,
} from "@/features/code-explorer/FileTreeNode";
import { formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useExplorerStore } from "@/stores/explorerStore";
import type { FileTreeNode } from "@/types";

/* ========================================================================== */
/* Tree construction                                                          */
/* ========================================================================== */

/** A node plus its resolved children. Directories synthesised by path land here too. */
export interface TreeEntry {
  readonly node: FileTreeNode;
  readonly children: TreeEntry[];
}

/** The tree, plus a path index so a deep link can be resolved in O(1). */
export interface TreeIndex {
  readonly roots: TreeEntry[];
  readonly byPath: ReadonlyMap<string, TreeEntry>;
  /** Total number of file (non-directory) nodes. */
  readonly fileCount: number;
  /** Total number of directory nodes, synthesised ones included. */
  readonly directoryCount: number;
}

const EMPTY_TREE: TreeIndex = {
  roots: [],
  byPath: new Map<string, TreeEntry>(),
  fileCount: 0,
  directoryCount: 0,
};

/** Directories first, then case-insensitive by name — the order the API already uses. */
function compareEntries(left: TreeEntry, right: TreeEntry): number {
  const leftIsDirectory = left.node.type === "dir";
  const rightIsDirectory = right.node.type === "dir";
  if (leftIsDirectory !== rightIsDirectory) {
    return leftIsDirectory ? -1 : 1;
  }
  const byName = left.node.name.toLowerCase().localeCompare(right.node.name.toLowerCase());
  return byName !== 0 ? byName : left.node.name.localeCompare(right.node.name);
}

function sortRecursively(entries: TreeEntry[]): void {
  entries.sort(compareEntries);
  for (const entry of entries) {
    if (entry.children.length > 0) {
      sortRecursively(entry.children);
    }
  }
}

/**
 * Fold a nested *or* flat `FileTreeNode[]` into one hierarchy keyed by path.
 *
 * Every node in the input is visited, whatever depth it arrives at. A node whose parent
 * directory is absent gets that directory synthesised, so a flat list of file paths produces
 * the same tree as a fully nested response.
 *
 * O(N log N) — one pass to index, one sort per level.
 */
export function buildFileTree(nodes: readonly FileTreeNode[] | undefined): TreeIndex {
  if (nodes === undefined || nodes.length === 0) {
    return EMPTY_TREE;
  }

  const entries = new Map<string, TreeEntry>();
  const roots: TreeEntry[] = [];

  /** Return (creating if needed) the entry for a directory path. */
  function ensureDirectory(path: string): TreeEntry | null {
    if (path === "") {
      return null;
    }
    const existing = entries.get(path);
    if (existing !== undefined) {
      return existing;
    }
    const slash = path.lastIndexOf("/");
    const name = slash === -1 ? path : path.slice(slash + 1);
    const entry: TreeEntry = {
      node: { name, path, type: "dir" },
      children: [],
    };
    entries.set(path, entry);
    const parent = ensureDirectory(slash === -1 ? "" : path.slice(0, slash));
    (parent === null ? roots : parent.children).push(entry);
    return entry;
  }

  /** Attach one API node, replacing a placeholder if we synthesised it earlier. */
  function attach(node: FileTreeNode): TreeEntry {
    const existing = entries.get(node.path);
    if (existing !== undefined) {
      // A real node always wins over a synthesised placeholder: it carries `language`,
      // `loc` and `size_bytes`. The children already collected stay attached.
      const merged: TreeEntry = { node, children: existing.children };
      entries.set(node.path, merged);
      const slash = node.path.lastIndexOf("/");
      const parent = ensureDirectory(slash === -1 ? "" : node.path.slice(0, slash));
      const siblings = parent === null ? roots : parent.children;
      const index = siblings.indexOf(existing);
      if (index === -1) {
        siblings.push(merged);
      } else {
        siblings[index] = merged;
      }
      return merged;
    }

    const entry: TreeEntry = { node, children: [] };
    entries.set(node.path, entry);
    const slash = node.path.lastIndexOf("/");
    const parent = ensureDirectory(slash === -1 ? "" : node.path.slice(0, slash));
    (parent === null ? roots : parent.children).push(entry);
    return entry;
  }

  function visit(node: FileTreeNode): void {
    attach(node);
    for (const child of node.children ?? []) {
      visit(child);
    }
  }

  for (const node of nodes) {
    visit(node);
  }

  sortRecursively(roots);

  let fileCount = 0;
  let directoryCount = 0;
  for (const entry of entries.values()) {
    if (entry.node.type === "dir") {
      directoryCount += 1;
    } else {
      fileCount += 1;
    }
  }

  return { roots, byPath: entries, fileCount, directoryCount };
}

/* ========================================================================== */
/* Flattening                                                                 */
/* ========================================================================== */

/** Above this many filter matches the tree stops and says how many it dropped. */
export const MAX_FILTER_MATCHES = 500;

/** Row height in px. Shared with the row component so both agree without a magic class. */
const ROW_HEIGHT = 24;

interface FlattenResult {
  readonly rows: FileTreeRow[];
  /** Matches beyond {@link MAX_FILTER_MATCHES} that were not rendered. */
  readonly droppedMatches: number;
}

/**
 * Paths to render when a filter is active: every match, plus every ancestor directory of a
 * match so the matches are reachable.
 */
function collectFilterMatches(
  index: TreeIndex,
  needle: string,
): { visible: Set<string>; matches: Set<string>; dropped: number } {
  const visible = new Set<string>();
  const matches = new Set<string>();
  let dropped = 0;

  for (const entry of index.byPath.values()) {
    if (entry.node.type === "dir") {
      continue;
    }
    if (!entry.node.path.toLowerCase().includes(needle)) {
      continue;
    }
    if (matches.size >= MAX_FILTER_MATCHES) {
      dropped += 1;
      continue;
    }
    matches.add(entry.node.path);
    visible.add(entry.node.path);
    let path = entry.node.path;
    for (;;) {
      const slash = path.lastIndexOf("/");
      if (slash === -1) {
        break;
      }
      path = path.slice(0, slash);
      if (visible.has(path)) {
        break;
      }
      visible.add(path);
    }
  }

  return { visible, matches, dropped };
}

/**
 * Depth-first walk producing the visible rows, in screen order.
 *
 * A directory contributes its children only when it is open — or, while filtering, when it is
 * on the way to a match, which is what makes a filter feel like it reveals rather than
 * replaces the tree.
 */
function flattenTree(
  index: TreeIndex,
  expanded: ReadonlySet<string>,
  filterNeedle: string,
): FlattenResult {
  const filtering = filterNeedle !== "";
  const filtered = filtering ? collectFilterMatches(index, filterNeedle) : null;
  const rows: FileTreeRow[] = [];

  function walk(entries: readonly TreeEntry[], depth: number): void {
    for (const entry of entries) {
      const path = entry.node.path;
      if (filtered !== null && !filtered.visible.has(path)) {
        continue;
      }
      const isDirectory = entry.node.type === "dir";
      const visibleChildren =
        filtered === null
          ? entry.children
          : entry.children.filter((child) => filtered.visible.has(child.node.path));
      const hasChildren = visibleChildren.length > 0;
      // While filtering every surviving directory is open: the reader asked to see through
      // it, and re-collapsing it would hide the match they were looking for.
      const isExpanded = isDirectory && hasChildren && (filtering || expanded.has(path));

      rows.push({
        node: entry.node,
        depth,
        isDirectory,
        hasChildren,
        isExpanded,
        isTest: isTestPath(path),
        childCount: visibleChildren.length,
      });

      if (isExpanded) {
        walk(visibleChildren, depth + 1);
      }
    }
  }

  walk(index.roots, 0);
  return { rows, droppedMatches: filtered?.dropped ?? 0 };
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

/** Props for {@link FileTree}. */
export interface FileTreeProps {
  /** The `GET /repositories/{id}/files` response. */
  nodes?: FileTreeNode[];
  /** Repository-relative path of the file currently open in the editor. */
  selectedPath?: string | null;
  /** Called when a file row is activated. */
  onSelectFile: (path: string, node: FileTreeNode) => void;
  isLoading?: boolean;
  /** A request failure. Renders {@link ErrorState}. */
  error?: unknown;
  onRetry?: () => void;
  className?: string;
}

/** Skeleton rows at plausible indents, so the tree does not jump when data lands. */
function TreeSkeleton(): React.JSX.Element {
  const indents = [0, 1, 1, 2, 2, 1, 0, 1, 2, 2, 1, 1];
  return (
    <div className="space-y-1 p-2" aria-busy="true" aria-live="polite">
      <span className="sr-only">Loading files…</span>
      {indents.map((indent, position) => (
        <div key={position} className="flex items-center gap-2" style={{ paddingLeft: indent * 12 }}>
          <Skeleton className="size-3 rounded-sm" />
          <Skeleton className={cn("h-3", position % 3 === 0 ? "w-32" : "w-24")} />
        </div>
      ))}
    </div>
  );
}

export function FileTree({
  nodes,
  selectedPath,
  onSelectFile,
  isLoading = false,
  error,
  onRetry,
  className,
}: FileTreeProps): React.JSX.Element {
  const filter = useExplorerStore((state) => state.filter);
  const setFilter = useExplorerStore((state) => state.setFilter);
  const expandedDirs = useExplorerStore((state) => state.expandedDirs);
  const toggleDir = useExplorerStore((state) => state.toggleDir);
  const revealPath = useExplorerStore((state) => state.revealPath);
  const collapseAll = useExplorerStore((state) => state.collapseAll);

  const index = React.useMemo(() => buildFileTree(nodes), [nodes]);
  const needle = filter.trim().toLowerCase();
  const { rows, droppedMatches } = React.useMemo(
    () => flattenTree(index, expandedDirs, needle),
    [index, expandedDirs, needle],
  );

  /* ---- Focus management ------------------------------------------------ */

  const [activePath, setActivePath] = React.useState<string | null>(null);
  const rowRefs = React.useRef(new Map<string, HTMLButtonElement>());
  const pendingFocus = React.useRef<string | null>(null);

  const registerRef = React.useCallback((path: string, element: HTMLButtonElement | null) => {
    if (element === null) {
      rowRefs.current.delete(path);
      return;
    }
    rowRefs.current.set(path, element);
    if (pendingFocus.current === path) {
      pendingFocus.current = null;
      element.focus();
    }
  }, []);

  /** Move the roving tab stop and take focus with it. */
  const focusRow = React.useCallback((path: string) => {
    setActivePath(path);
    const element = rowRefs.current.get(path);
    if (element === undefined) {
      // The row has not been painted yet (we just expanded its parent). `registerRef`
      // finishes the job when it mounts.
      pendingFocus.current = path;
      return;
    }
    element.focus();
  }, []);

  // A deep link, or a file opened from search: make its row the tab stop and scroll it into
  // view — without stealing focus, which would yank the caret out of the editor.
  React.useEffect(() => {
    if (selectedPath === null || selectedPath === undefined || selectedPath === "") {
      return;
    }
    revealPath(selectedPath);
    setActivePath(selectedPath);
  }, [revealPath, selectedPath]);

  React.useEffect(() => {
    if (selectedPath === null || selectedPath === undefined) {
      return;
    }
    rowRefs.current.get(selectedPath)?.scrollIntoView({ block: "nearest" });
  }, [rows, selectedPath]);

  // The active row can disappear (a filter, or a collapsed ancestor). Fall back to the first
  // row so the tree never loses its single tab stop.
  const activeIndex = React.useMemo(() => {
    if (activePath === null) {
      return 0;
    }
    const found = rows.findIndex((row) => row.node.path === activePath);
    return found === -1 ? 0 : found;
  }, [activePath, rows]);

  const effectiveActivePath = rows[activeIndex]?.node.path ?? null;

  /* ---- Activation ----------------------------------------------------- */

  const handleActivate = React.useCallback(
    (row: FileTreeRow) => {
      setActivePath(row.node.path);
      if (row.isDirectory) {
        if (row.hasChildren && needle === "") {
          toggleDir(row.node.path);
        }
        return;
      }
      onSelectFile(row.node.path, row.node);
    },
    [needle, onSelectFile, toggleDir],
  );

  /* ---- Keyboard ------------------------------------------------------- */

  const handleKeyDown = React.useCallback(
    (event: React.KeyboardEvent<HTMLDivElement>) => {
      if (rows.length === 0) {
        return;
      }
      const current = rows[activeIndex];
      if (current === undefined) {
        return;
      }

      const moveTo = (nextIndex: number): void => {
        const target = rows[Math.min(rows.length - 1, Math.max(0, nextIndex))];
        if (target !== undefined) {
          event.preventDefault();
          focusRow(target.node.path);
        }
      };

      switch (event.key) {
        case "ArrowDown":
          moveTo(activeIndex + 1);
          return;
        case "ArrowUp":
          moveTo(activeIndex - 1);
          return;
        case "Home":
          moveTo(0);
          return;
        case "End":
          moveTo(rows.length - 1);
          return;
        case "ArrowRight": {
          if (!current.isDirectory || !current.hasChildren) {
            return;
          }
          event.preventDefault();
          if (current.isExpanded) {
            moveTo(activeIndex + 1);
          } else if (needle === "") {
            toggleDir(current.node.path);
          }
          return;
        }
        case "ArrowLeft": {
          event.preventDefault();
          if (current.isDirectory && current.isExpanded && needle === "") {
            toggleDir(current.node.path);
            return;
          }
          // Ascend: the nearest earlier row one level shallower is this row's parent.
          for (let position = activeIndex - 1; position >= 0; position -= 1) {
            const candidate = rows[position];
            if (candidate !== undefined && candidate.depth < current.depth) {
              focusRow(candidate.node.path);
              return;
            }
          }
          return;
        }
        default:
          return;
      }
    },
    [activeIndex, focusRow, needle, rows, toggleDir],
  );

  /* ---- Body ----------------------------------------------------------- */

  const selectedAncestors = React.useMemo(() => {
    if (selectedPath === null || selectedPath === undefined || selectedPath === "") {
      return new Set<string>();
    }
    const result = new Set<string>();
    let path = selectedPath;
    for (;;) {
      const slash = path.lastIndexOf("/");
      if (slash === -1) {
        break;
      }
      path = path.slice(0, slash);
      result.add(path);
    }
    return result;
  }, [selectedPath]);

  let body: React.JSX.Element;
  if (error !== undefined && error !== null) {
    body = (
      <ErrorState
        error={error}
        size="sm"
        bordered={false}
        title="The file tree could not be loaded"
        onRetry={onRetry}
        className="px-3"
      />
    );
  } else if (isLoading) {
    body = <TreeSkeleton />;
  } else if (index.fileCount === 0) {
    body = (
      <EmptyState
        icon={FolderTree}
        size="sm"
        bordered={false}
        title="No indexed files"
        description="This repository has not been indexed yet, so there is nothing to browse. Run an analysis from the repository overview."
      />
    );
  } else if (rows.length === 0) {
    body = (
      <EmptyState
        icon={FileQuestion}
        size="sm"
        bordered={false}
        title="No files match"
        description={
          <>
            Nothing in {formatNumber(index.fileCount)} files matches{" "}
            <span className="font-mono text-foreground">{filter.trim()}</span>.
          </>
        }
      />
    );
  } else {
    body = (
      <div
        role="tree"
        aria-label="Repository files"
        aria-multiselectable={false}
        onKeyDown={handleKeyDown}
        className="p-1"
      >
        {rows.map((row) => (
          <FileTreeNodeRow
            key={row.node.path}
            row={row}
            height={ROW_HEIGHT}
            isSelected={row.node.path === selectedPath}
            isActive={row.node.path === effectiveActivePath}
            isOnSelectedPath={selectedAncestors.has(row.node.path)}
            highlight={needle === "" ? undefined : filter.trim()}
            onActivate={handleActivate}
            registerRef={registerRef}
          />
        ))}
        {droppedMatches > 0 ? (
          <p className="px-2 py-2 text-[11px] leading-relaxed text-muted-foreground">
            Showing the first {formatNumber(MAX_FILTER_MATCHES)} matches;{" "}
            {formatNumber(droppedMatches)} more are hidden. Narrow the filter to see them.
          </p>
        ) : null}
      </div>
    );
  }

  return (
    <div className={cn("flex min-h-0 min-w-0 flex-col bg-card", className)}>
      {/* Filter ---------------------------------------------------------- */}
      <div className="flex shrink-0 items-center gap-1.5 border-b border-border p-2">
        <div className="relative min-w-0 flex-1">
          <Input
            type="search"
            value={filter}
            onChange={(event) => {
              setFilter(event.target.value);
            }}
            onKeyDown={(event) => {
              if (event.key === "Escape" && filter !== "") {
                event.preventDefault();
                setFilter("");
              }
            }}
            placeholder="Filter files…"
            aria-label="Filter files by path"
            className="h-7 pr-7 text-xs"
          />
          {filter === "" ? null : (
            <button
              type="button"
              aria-label="Clear the file filter"
              onClick={() => {
                setFilter("");
              }}
              className="absolute right-1 top-1/2 flex size-5 -translate-y-1/2 items-center justify-center rounded-sm text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <X aria-hidden="true" className="size-3" />
            </button>
          )}
        </div>
        <SimpleTooltip label="Collapse all folders">
          <button
            type="button"
            aria-label="Collapse all folders"
            onClick={collapseAll}
            className="flex size-7 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <ListCollapse aria-hidden="true" className="size-3.5" />
          </button>
        </SimpleTooltip>
      </div>

      {/* Rows ------------------------------------------------------------ */}
      <ScrollArea className="min-h-0 flex-1" horizontal>
        {body}
      </ScrollArea>

      {/* Footer ---------------------------------------------------------- */}
      {index.fileCount === 0 ? null : (
        <div className="shrink-0 border-t border-border px-2.5 py-1.5 font-mono text-[10px] tabular-nums text-muted-foreground">
          {formatNumber(index.fileCount)} files · {formatNumber(index.directoryCount)} folders
        </div>
      )}
    </div>
  );
}

export default FileTree;
