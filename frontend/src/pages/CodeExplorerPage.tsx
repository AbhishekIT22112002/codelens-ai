/**
 * The code explorer — spec section 14.
 *
 * ```
 * ┌─────────────┬─────────────────────┬───────────────┐
 * │ Files       │ Monaco              │ Symbol        │
 * │ Outline     │                     │  signature    │
 * │             │                     │  metrics      │
 * │             │                     │  callers      │
 * └─────────────┴─────────────────────┴───────────────┘
 * ```
 *
 * ## The URL is the address of a line of code
 *
 * `?path=&line=&symbol=` is the app-wide deep-link contract (`codeExplorerPath` in
 * `components/layout/CommandPalette.tsx`, used by findings, hotspots and the dashboard). It is
 * read here as the source of truth for *what is on screen*: the editor, the tree's selection
 * and the symbol pane are all derived from it, and every navigation inside the page writes it
 * back. That is what makes "look at this function" something a reviewer can paste into a pull
 * request, and it is why selection does not live in `explorerStore`.
 *
 * Switching file **pushes** a history entry; moving to a line or a symbol inside the same file
 * **replaces** it — so Back walks the files you read rather than every click inside one.
 *
 * ## Layout
 *
 * Two pointer-drag separators, no `react-resizable-panels`: a splitter is a pointer capture, a
 * clamp and a write to the store, and the store persists the widths (`explorerStore`). Both
 * separators follow the ARIA window-splitter pattern, so the panes are resizable from the
 * keyboard too — Arrow keys nudge, Home/End go to the extremes.
 *
 * Below 1024px there is no room for three columns, so the side panes collapse into sheets
 * opened from the toolbar and the editor takes the full width. `EXPLORER_COLLAPSE_WIDTH` in
 * `explorerStore` is the single definition of that threshold.
 */

import {
  Columns3,
  FileCode2,
  FolderTree,
  ListTree,
  PanelLeftClose,
  PanelLeftOpen,
  PanelRightClose,
  PanelRightOpen,
  Search,
} from "lucide-react";
import * as React from "react";
import { useParams, useSearchParams } from "react-router-dom";

import { ErrorState } from "@/components/common/ErrorState";
import { Button } from "@/components/ui/button";
import { Kbd } from "@/components/ui/kbd";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { CodeViewer } from "@/features/code-explorer/CodeViewer";
import { ExplorerSearch, type ExplorerSearchTarget } from "@/features/code-explorer/ExplorerSearch";
import { FileTree } from "@/features/code-explorer/FileTree";
import { SymbolOutline } from "@/features/code-explorer/SymbolOutline";
import { SymbolPanel } from "@/features/code-explorer/SymbolPanel";
import { useFileContent, useFileTree } from "@/hooks/useGraph";
import { cn } from "@/lib/utils";
import {
  clampWidth,
  EXPLORER_COLLAPSE_WIDTH,
  PANEL_WIDTH,
  TREE_WIDTH,
  useExplorerStore,
} from "@/stores/explorerStore";
import type { CodeSymbol, UUID } from "@/types";

/* ========================================================================== */
/* Viewport                                                                   */
/* ========================================================================== */

/**
 * Whether the viewport is wide enough for three columns.
 *
 * `matchMedia` through `useSyncExternalStore` rather than a resize listener: the browser
 * evaluates the query, and React reads a snapshot, so no state update happens on a resize
 * that does not cross the threshold.
 */
function useIsWideViewport(): boolean {
  const query = `(min-width: ${String(EXPLORER_COLLAPSE_WIDTH)}px)`;

  const subscribe = React.useCallback(
    (onStoreChange: () => void) => {
      if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
        return () => undefined;
      }
      const list = window.matchMedia(query);
      list.addEventListener("change", onStoreChange);
      return () => {
        list.removeEventListener("change", onStoreChange);
      };
    },
    [query],
  );

  const getSnapshot = React.useCallback(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
      return true;
    }
    return window.matchMedia(query).matches;
  }, [query]);

  return React.useSyncExternalStore(subscribe, getSnapshot, () => true);
}

/* ========================================================================== */
/* Splitter                                                                   */
/* ========================================================================== */

interface PaneDividerProps {
  /** Current width of the pane this divider resizes, in px. */
  width: number;
  bounds: { readonly min: number; readonly max: number };
  /** Width a double-click restores. */
  defaultWidth: number;
  onResize: (width: number) => void;
  /** `true` when the pane sits to the *right* of the divider, so dragging left grows it. */
  inverted?: boolean;
  label: string;
}

/** Nudge per arrow key, and per arrow key with Shift held. */
const NUDGE_PX = 16;
const NUDGE_LARGE_PX = 64;

/**
 * A draggable, focusable separator.
 *
 * Pointer capture is what makes the drag survive the cursor leaving the 4px hit area — without
 * it, a fast drag drops the gesture the moment the pointer crosses into the editor, which is
 * the single most common bug in a hand-rolled splitter.
 */
function PaneDivider({
  width,
  bounds,
  defaultWidth,
  onResize,
  inverted = false,
  label,
}: PaneDividerProps): React.JSX.Element {
  const origin = React.useRef<{ x: number; width: number } | null>(null);
  const [isDragging, setDragging] = React.useState(false);

  const handlePointerDown = (event: React.PointerEvent<HTMLDivElement>): void => {
    if (event.button !== 0) {
      return;
    }
    event.preventDefault();
    origin.current = { x: event.clientX, width };
    event.currentTarget.setPointerCapture(event.pointerId);
    setDragging(true);
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLDivElement>): void => {
    const start = origin.current;
    if (start === null) {
      return;
    }
    const delta = event.clientX - start.x;
    onResize(clampWidth(start.width + (inverted ? -delta : delta), bounds));
  };

  const endDrag = (event: React.PointerEvent<HTMLDivElement>): void => {
    if (origin.current === null) {
      return;
    }
    origin.current = null;
    setDragging(false);
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLDivElement>): void => {
    const step = event.shiftKey ? NUDGE_LARGE_PX : NUDGE_PX;
    const grow = inverted ? -step : step;
    switch (event.key) {
      case "ArrowLeft":
        event.preventDefault();
        onResize(clampWidth(width - grow, bounds));
        return;
      case "ArrowRight":
        event.preventDefault();
        onResize(clampWidth(width + grow, bounds));
        return;
      case "Home":
        event.preventDefault();
        onResize(bounds.min);
        return;
      case "End":
        event.preventDefault();
        onResize(bounds.max);
        return;
      default:
        return;
    }
  };

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuenow={width}
      aria-valuemin={bounds.min}
      aria-valuemax={bounds.max}
      tabIndex={0}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={endDrag}
      onPointerCancel={endDrag}
      onKeyDown={handleKeyDown}
      onDoubleClick={() => {
        onResize(defaultWidth);
      }}
      className={cn(
        "group relative w-px shrink-0 cursor-col-resize bg-border outline-none",
        "before:absolute before:inset-y-0 before:-left-1 before:-right-1 before:content-['']",
        "hover:bg-primary/60 focus-visible:bg-primary",
        isDragging && "bg-primary",
      )}
    />
  );
}

/* ========================================================================== */
/* Page                                                                       */
/* ========================================================================== */

const PARAM_PATH = "path";
const PARAM_LINE = "line";
const PARAM_SYMBOL = "symbol";

/** Stable stand-in for a file whose symbols have not arrived (or that has none). */
const NO_SYMBOLS: CodeSymbol[] = [];

export default function CodeExplorerPage(): React.JSX.Element {
  const { repoId } = useParams<{ repoId: string }>();
  const repositoryId: UUID | undefined = repoId;
  const [searchParams, setSearchParams] = useSearchParams();
  const isWide = useIsWideViewport();

  const treeWidth = useExplorerStore((state) => state.treeWidth);
  const panelWidth = useExplorerStore((state) => state.panelWidth);
  const treeVisible = useExplorerStore((state) => state.treeVisible);
  const panelVisible = useExplorerStore((state) => state.panelVisible);
  const setTreeWidth = useExplorerStore((state) => state.setTreeWidth);
  const setPanelWidth = useExplorerStore((state) => state.setPanelWidth);
  const toggleTree = useExplorerStore((state) => state.toggleTree);
  const togglePanel = useExplorerStore((state) => state.togglePanel);
  const resetWidths = useExplorerStore((state) => state.resetWidths);
  const lastPath = useExplorerStore((state) => state.lastPath);
  const setLastPath = useExplorerStore((state) => state.setLastPath);

  const [searchOpen, setSearchOpen] = React.useState(false);
  const [treeSheetOpen, setTreeSheetOpen] = React.useState(false);
  const [panelSheetOpen, setPanelSheetOpen] = React.useState(false);
  const [activeLine, setActiveLine] = React.useState<number | null>(null);
  const [sidebarTab, setSidebarTab] = React.useState<"files" | "outline">("files");

  /* ---- URL state ------------------------------------------------------- */

  const path = searchParams.get(PARAM_PATH);
  const symbolId = searchParams.get(PARAM_SYMBOL);
  const lineParam = searchParams.get(PARAM_LINE);
  const targetLine = React.useMemo(() => {
    const parsed = Number.parseInt(lineParam ?? "", 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  }, [lineParam]);

  /**
   * Write the three parameters at once.
   *
   * `push` when the file changes so Back returns to the previous file; `replace` for a move
   * within one file, so a walk down a call chain does not fill the history with near-duplicates.
   */
  const navigateTo = React.useCallback(
    (next: { path: string; line?: number | null; symbolId?: UUID | null }) => {
      const params = new URLSearchParams();
      params.set(PARAM_PATH, next.path);
      if (next.line !== null && next.line !== undefined && next.line > 0) {
        params.set(PARAM_LINE, String(next.line));
      }
      if (next.symbolId !== null && next.symbolId !== undefined && next.symbolId !== "") {
        params.set(PARAM_SYMBOL, next.symbolId);
      }
      setSearchParams(params, { replace: next.path === path });
    },
    [path, setSearchParams],
  );

  // A bare `/code` visit resumes the file that was last read, so returning to the tab lands
  // somewhere useful instead of on an empty editor.
  React.useEffect(() => {
    if (path === null && lastPath !== null && lastPath !== "") {
      setSearchParams(new URLSearchParams({ [PARAM_PATH]: lastPath }), { replace: true });
    }
  }, [lastPath, path, setSearchParams]);

  React.useEffect(() => {
    if (path !== null && path !== "" && path !== lastPath) {
      setLastPath(path);
    }
  }, [lastPath, path, setLastPath]);

  // The caret's line belongs to a file; keep it from leaking into the next one.
  React.useEffect(() => {
    setActiveLine(null);
  }, [path]);

  /* ---- Quick open ------------------------------------------------------ */

  React.useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key.toLowerCase() !== "p" || !(event.metaKey || event.ctrlKey)) {
        return;
      }
      event.preventDefault();
      setSearchOpen(true);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
    };
  }, []);

  /* ---- Data ------------------------------------------------------------ */

  const treeQuery = useFileTree(repositoryId);
  const fileQuery = useFileContent(repositoryId, path ?? undefined);
  // One stable reference for "no symbols", so the memo below and the outline's own memos are
  // not invalidated by a fresh empty array on every render.
  const fileSymbols = React.useMemo(
    () => fileQuery.data?.symbols ?? NO_SYMBOLS,
    [fileQuery.data],
  );

  const selectedSymbol = React.useMemo<CodeSymbol | null>(() => {
    if (symbolId === null || symbolId === "") {
      return null;
    }
    return fileSymbols.find((symbol) => symbol.id === symbolId) ?? null;
  }, [fileSymbols, symbolId]);

  /* ---- Handlers -------------------------------------------------------- */

  const handleSelectFile = React.useCallback(
    (nextPath: string) => {
      setTreeSheetOpen(false);
      navigateTo({ path: nextPath });
    },
    [navigateTo],
  );

  /** Jump to a symbol — in this file or another one — and select it. */
  const handleSelectSymbol = React.useCallback(
    (symbol: CodeSymbol) => {
      const targetPath = symbol.file_path ?? path;
      if (targetPath === null || targetPath === "") {
        return;
      }
      navigateTo({
        path: targetPath,
        line: symbol.start_line ?? null,
        symbolId: symbol.id,
      });
      if (!isWide) {
        setPanelSheetOpen(true);
      }
    },
    [isWide, navigateTo, path],
  );

  const handleSearchOpen = React.useCallback(
    (target: ExplorerSearchTarget) => {
      navigateTo({ path: target.path, line: target.line, symbolId: target.symbolId });
    },
    [navigateTo],
  );

  /* ---- Guard ----------------------------------------------------------- */

  if (repositoryId === undefined) {
    return (
      <div className="p-6">
        <ErrorState
          title="No repository in the URL"
          description="The code explorer needs a repository. Open one from the repository list."
        />
      </div>
    );
  }

  /* ---- Panes ----------------------------------------------------------- */

  const sidebar = (
    <Tabs
      value={sidebarTab}
      onValueChange={(value) => {
        setSidebarTab(value === "outline" ? "outline" : "files");
      }}
      className="flex min-h-0 min-w-0 flex-1 flex-col"
    >
      <TabsList variant="underline" className="h-9 shrink-0 gap-3 px-2">
        <TabsTrigger value="files" className="h-9 gap-1.5 text-xs">
          <FolderTree aria-hidden="true" />
          Files
        </TabsTrigger>
        <TabsTrigger value="outline" className="h-9 gap-1.5 text-xs">
          <ListTree aria-hidden="true" />
          Outline
        </TabsTrigger>
      </TabsList>

      <TabsContent value="files" className="mt-0 min-h-0 flex-1 focus-visible:ring-0">
        <FileTree
          nodes={treeQuery.data}
          selectedPath={path}
          onSelectFile={handleSelectFile}
          isLoading={treeQuery.isLoading}
          error={treeQuery.isError ? treeQuery.error : undefined}
          onRetry={() => {
            void treeQuery.refetch();
          }}
          className="h-full"
        />
      </TabsContent>

      <TabsContent value="outline" className="mt-0 min-h-0 flex-1 focus-visible:ring-0">
        {path === null || path === "" ? (
          <p className="px-3 py-4 text-xs leading-relaxed text-muted-foreground">
            Open a file to see its symbols.
          </p>
        ) : (
          <SymbolOutline
            symbols={fileSymbols}
            selectedSymbolId={symbolId}
            activeLine={activeLine}
            onSelect={handleSelectSymbol}
            isLoading={fileQuery.isLoading}
            className="h-full"
          />
        )}
      </TabsContent>
    </Tabs>
  );

  const symbolPane = (
    <SymbolPanel
      repositoryId={repositoryId}
      symbolId={symbolId}
      fallback={selectedSymbol}
      onOpenSymbol={handleSelectSymbol}
      className="h-full"
    />
  );

  /* ---- Render ---------------------------------------------------------- */

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* Toolbar --------------------------------------------------------- */}
      <div className="flex h-10 shrink-0 items-center gap-1.5 border-b border-border bg-background px-2">
        {isWide ? (
          <SimpleTooltip label={treeVisible ? "Hide the file tree" : "Show the file tree"}>
            <Button
              variant="ghost"
              size="icon"
              className="size-7"
              aria-label={treeVisible ? "Hide the file tree" : "Show the file tree"}
              onClick={toggleTree}
            >
              {treeVisible ? <PanelLeftClose aria-hidden="true" /> : <PanelLeftOpen aria-hidden="true" />}
            </Button>
          </SimpleTooltip>
        ) : (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setTreeSheetOpen(true);
            }}
          >
            <FolderTree aria-hidden="true" />
            Files
          </Button>
        )}

        <Button
          variant="outline"
          size="sm"
          className="min-w-0 flex-1 justify-start gap-2 font-normal text-muted-foreground"
          onClick={() => {
            setSearchOpen(true);
          }}
        >
          <Search aria-hidden="true" />
          <span className="truncate">Find a file or symbol…</span>
          <span className="ml-auto hidden items-center gap-1 sm:flex">
            <Kbd>⌘</Kbd>
            <Kbd>P</Kbd>
          </span>
        </Button>

        {isWide ? (
          <>
            <SimpleTooltip label="Reset the pane widths">
              <Button
                variant="ghost"
                size="icon"
                className="size-7"
                aria-label="Reset the pane widths"
                onClick={resetWidths}
              >
                <Columns3 aria-hidden="true" />
              </Button>
            </SimpleTooltip>
            <SimpleTooltip label={panelVisible ? "Hide the symbol pane" : "Show the symbol pane"}>
              <Button
                variant="ghost"
                size="icon"
                className="size-7"
                aria-label={panelVisible ? "Hide the symbol pane" : "Show the symbol pane"}
                onClick={togglePanel}
              >
                {panelVisible ? (
                  <PanelRightClose aria-hidden="true" />
                ) : (
                  <PanelRightOpen aria-hidden="true" />
                )}
              </Button>
            </SimpleTooltip>
          </>
        ) : (
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              setPanelSheetOpen(true);
            }}
          >
            <FileCode2 aria-hidden="true" />
            Symbol
          </Button>
        )}
      </div>

      {/* Panes ----------------------------------------------------------- */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        {isWide && treeVisible ? (
          <>
            <div
              style={{ width: treeWidth }}
              className="flex min-h-0 shrink-0 flex-col border-r border-border"
            >
              {sidebar}
            </div>
            <PaneDivider
              width={treeWidth}
              bounds={TREE_WIDTH}
              defaultWidth={TREE_WIDTH.default}
              onResize={setTreeWidth}
              label="Resize the file tree"
            />
          </>
        ) : null}

        <CodeViewer
          path={path}
          file={fileQuery.data}
          isLoading={fileQuery.isLoading}
          error={fileQuery.isError ? fileQuery.error : undefined}
          onRetry={() => {
            void fileQuery.refetch();
          }}
          targetLine={targetLine}
          selectedSymbolId={symbolId}
          onSelectSymbol={handleSelectSymbol}
          onActiveLineChange={setActiveLine}
          className="min-w-0 flex-1"
        />

        {isWide && panelVisible ? (
          <>
            <PaneDivider
              width={panelWidth}
              bounds={PANEL_WIDTH}
              defaultWidth={PANEL_WIDTH.default}
              onResize={setPanelWidth}
              inverted
              label="Resize the symbol pane"
            />
            <div
              style={{ width: panelWidth }}
              className="flex min-h-0 shrink-0 flex-col border-l border-border"
            >
              {symbolPane}
            </div>
          </>
        ) : null}
      </div>

      {/* Collapsed panes, below 1024px ----------------------------------- */}
      <Sheet open={!isWide && treeSheetOpen} onOpenChange={setTreeSheetOpen}>
        <SheetContent side="left" className="w-[88vw] gap-0 p-0 sm:max-w-sm">
          <SheetHeader className="sr-only">
            <SheetTitle>Repository files</SheetTitle>
            <SheetDescription>
              Browse the indexed files of this repository, or jump to a symbol in the open file.
            </SheetDescription>
          </SheetHeader>
          <div className="flex min-h-0 flex-1 flex-col">{sidebar}</div>
        </SheetContent>
      </Sheet>

      <Sheet open={!isWide && panelSheetOpen} onOpenChange={setPanelSheetOpen}>
        <SheetContent side="right" className="w-[88vw] gap-0 p-0 sm:max-w-sm">
          <SheetHeader className="sr-only">
            <SheetTitle>Selected symbol</SheetTitle>
            <SheetDescription>
              The selected symbol's signature, metrics and dependency neighbourhood.
            </SheetDescription>
          </SheetHeader>
          <div className="flex min-h-0 flex-1 flex-col pt-8">{symbolPane}</div>
        </SheetContent>
      </Sheet>

      <ExplorerSearch
        repositoryId={repositoryId}
        open={searchOpen}
        onOpenChange={setSearchOpen}
        onOpen={handleSearchOpen}
      />
    </div>
  );
}
