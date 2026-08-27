/**
 * The architecture explorer — spec sections 13 and 45.
 *
 * The GitHub pull request is where CodeLens normally speaks; this is the screen a reader
 * opens when a comment there raised a question the comment could not answer: *what actually
 * depends on this?* So it is built for investigation — a canvas that can be walked outward
 * one hop at a time, with a toolbar that narrows rather than a wizard that starts over.
 *
 * ## Where each piece of state lives
 *
 * | State                              | Home                                  |
 * | ---------------------------------- | ------------------------------------- |
 * | the graph itself                   | TanStack Query (`useGraph`)           |
 * | root, depth, edge types, layout, … | `stores/graphStore` (view state only) |
 * | node positions and drag            | `GraphCanvas` (derived, then local)   |
 *
 * The page is the only thing that talks to the network, and the only thing that knows how
 * the pieces connect. Everything below it takes props or reads the store.
 *
 * ## Expansion is a merge, not a re-root
 *
 * Double-clicking a node pushes it onto `graphStore.expansions`; the page then holds one
 * extra one-hop query per entry (bounded by `MAX_EXPANSIONS`) and merges the responses into
 * a single node/edge set, base first. That is what makes the canvas feel like a map being
 * uncovered rather than a series of unrelated pictures. Re-rooting — which *does* replace
 * the picture — is a separate, explicit action: the search box, or "walk from here".
 *
 * ## Honesty about bounds
 *
 * `stats.indexed === 0` means "this repository has never been indexed", which is a different
 * answer from "this repository has no dependencies" — the API distinguishes them and so does
 * this page. `truncated` is surfaced by {@link GraphControls} with the exact number of nodes
 * left out. A graph is a claim about blast radius, and a partial graph presented as complete
 * would be the most expensive kind of wrong this product can be.
 */

import { useQueries } from "@tanstack/react-query";
import { Panel } from "@xyflow/react";
import { Boxes, Crosshair, Network, X } from "lucide-react";
import * as React from "react";

import { cn } from "@/lib/utils";
import { Link, useParams } from "react-router-dom";

import { graph as graphApi } from "@/api";
import { queryKeys } from "@/app/query-keys";
import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Kbd } from "@/components/ui/kbd";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { CycleWarnings } from "@/features/architecture/CycleWarnings";
import { GraphCanvas, type GraphCanvasHandle } from "@/features/architecture/GraphCanvas";
import { GraphControls } from "@/features/architecture/GraphControls";
import { GraphLegend } from "@/features/architecture/GraphLegend";
import { GraphSearch } from "@/features/architecture/GraphSearch";
import { NodeInspector } from "@/features/architecture/NodeInspector";
import { useGraph } from "@/hooks/useGraph";
import { useRepository } from "@/hooks/useRepositories";
import { formatNumber, truncateMiddle } from "@/lib/format";
import {
  DEFAULT_GRAPH_LIMIT,
  useGraphQueryParams,
  useGraphStore,
} from "@/stores/graphStore";
import type { GraphEdge, GraphNode, GraphResponse, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Tuning                                                                     */
/* -------------------------------------------------------------------------- */

/** Symbol nodes requested for the base slice. The API caps this at 5000. */
const BASE_NODE_LIMIT = DEFAULT_GRAPH_LIMIT;

/**
 * Symbol nodes requested per expansion.
 *
 * One hop off one node should never dominate the picture it was expanded into, and a symbol
 * with 400 callers is exactly the symbol somebody double-clicks.
 */
const EXPANSION_NODE_LIMIT = 120;

/** Hops fetched by an expansion: the immediate neighbourhood, nothing more. */
const EXPANSION_DEPTH = 1;

/**
 * How long a graph slice is trusted.
 *
 * A dependency graph changes only when a commit is indexed, and that path already
 * invalidates `queryKeys.repositories.detail(id)`. Five minutes rather than the client-wide
 * 30 seconds keeps a session of expansions from re-fetching the frame around them.
 */
const GRAPH_STALE_TIME_MS = 5 * 60_000;

/* -------------------------------------------------------------------------- */
/* Merge                                                                      */
/* -------------------------------------------------------------------------- */

interface MergedGraph {
  nodes: GraphNode[];
  edges: GraphEdge[];
  nodesById: ReadonlyMap<string, GraphNode>;
  cycles: string[][];
  stats: Record<string, number> | undefined;
  truncated: boolean;
}

/**
 * Fold the base slice and every expansion into one graph.
 *
 * Base first, and first writer wins: a node already in the picture keeps the `depth` and
 * flags it was drawn with, so expanding around the edges never re-labels the middle.
 * `O(n + e)` in the total across responses.
 */
function mergeResponses(responses: readonly (GraphResponse | undefined)[]): MergedGraph {
  const nodesById = new Map<string, GraphNode>();
  const edgesById = new Map<string, GraphEdge>();
  const cycles: string[][] = [];
  const cycleKeys = new Set<string>();
  let truncated = false;
  let stats: Record<string, number> | undefined;

  for (const response of responses) {
    if (response === undefined) {
      continue;
    }
    stats = stats ?? response.stats;
    truncated = truncated || response.truncated === true;

    for (const node of response.nodes ?? []) {
      if (!nodesById.has(node.id)) {
        nodesById.set(node.id, node);
      }
    }
    for (const edge of response.edges ?? []) {
      if (!edgesById.has(edge.id)) {
        edgesById.set(edge.id, edge);
      }
    }
    for (const cycle of response.cycles ?? []) {
      const key = cycle.join("→");
      if (!cycleKeys.has(key)) {
        cycleKeys.add(key);
        cycles.push(cycle);
      }
    }
  }

  // Edges whose other end was never returned would draw to nowhere.
  const edges = [...edgesById.values()].filter(
    (edge) => nodesById.has(edge.source) && nodesById.has(edge.target),
  );

  return { nodes: [...nodesById.values()], edges, nodesById, cycles, stats, truncated };
}

/**
 * Return the previous array when every element is referentially identical.
 *
 * `useQueries` builds a fresh results array on every render, so memoising the merge on it
 * directly would re-merge — and therefore re-layout — on every keystroke anywhere on the
 * page. Comparing element by element gives a reference that only changes when a slice
 * actually changes, which is what the merge and the layout below depend on.
 */
function useStableArray<T>(items: readonly T[]): readonly T[] {
  const ref = React.useRef<readonly T[]>(items);
  const previous = ref.current;
  const unchanged =
    previous.length === items.length && previous.every((item, index) => item === items[index]);
  if (!unchanged) {
    ref.current = items;
  }
  return ref.current;
}

/* -------------------------------------------------------------------------- */
/* Skeleton                                                                   */
/* -------------------------------------------------------------------------- */

/** First load. Shaped like the real screen, so nothing jumps when it arrives. */
function ArchitectureSkeleton(): React.JSX.Element {
  return (
    <div className="flex h-full min-h-[38rem] flex-col gap-3 p-4" aria-busy="true">
      <span className="sr-only">Loading the dependency graph</span>
      <div className="space-y-2">
        <Skeleton className="h-6 w-48" />
        <Skeleton className="h-4 w-72" />
      </div>
      <Skeleton className="h-9 w-full max-w-md rounded-md" />
      <Skeleton className="h-[4.5rem] w-full rounded-lg" />
      <div className="flex min-h-0 flex-1 flex-col gap-3 lg:flex-row">
        <Skeleton className="min-h-[24rem] flex-1 rounded-lg lg:min-h-0" />
        <div className="flex w-full shrink-0 flex-col gap-3 lg:w-[21rem]">
          <Skeleton className="h-64 rounded-lg" />
          <Skeleton className="h-40 rounded-lg" />
        </div>
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

export default function ArchitecturePage(): React.JSX.Element {
  const { repoId } = useParams<{ repoId: string }>();
  const repositoryId: UUID | undefined = repoId;
  const repositoryKey: UUID = repositoryId ?? "";
  const hasRepository = repositoryId !== undefined;

  const canvasRef = React.useRef<GraphCanvasHandle>(null);

  /* ---- View state ----------------------------------------------------- */

  const rootNodeId = useGraphStore((state) => state.rootNodeId);
  const expansions = useGraphStore((state) => state.expansions);
  const selectedNodeId = useGraphStore((state) => state.selectedNodeId);
  const direction = useGraphStore((state) => state.direction);
  const includeFiles = useGraphStore((state) => state.includeFiles);
  const relationshipTypes = useGraphStore((state) => state.relationshipTypes);
  const selectNode = useGraphStore((state) => state.selectNode);
  const setRoot = useGraphStore((state) => state.setRoot);
  const expandNode = useGraphStore((state) => state.expandNode);
  const setHighlight = useGraphStore((state) => state.setHighlight);
  const clearHighlight = useGraphStore((state) => state.clearHighlight);
  const reset = useGraphStore((state) => state.reset);

  // A root or a selection from one repository means nothing in another. This runs after the
  // first paint, so navigating straight from one repository's explorer to another's can fire
  // one query with the outgoing root before the reset lands. That costs one cached round trip
  // and is the cheaper trade against stamping the repository id into a store that is
  // documented to hold view state only.
  React.useEffect(() => {
    reset();
  }, [repositoryId, reset]);

  /* ---- Reads ----------------------------------------------------------- */

  const repositoryQuery = useRepository(repositoryId, { staleTime: 60_000 });
  const repository = repositoryQuery.data;

  const params = useGraphQueryParams(BASE_NODE_LIMIT);
  const baseQuery = useGraph(repositoryId, params, { staleTime: GRAPH_STALE_TIME_MS });

  /* ---- Expansions ------------------------------------------------------ */

  const expansionResults = useQueries({
    queries: expansions.map((root) => {
      const expansionParams = {
        root,
        depth: EXPANSION_DEPTH,
        types: [...relationshipTypes],
        direction,
        include_files: includeFiles,
        limit: EXPANSION_NODE_LIMIT,
      };
      return {
        queryKey: queryKeys.repositories.graph(repositoryKey, expansionParams),
        queryFn: (): Promise<GraphResponse> => graphApi.graph(repositoryKey, expansionParams),
        enabled: hasRepository,
        staleTime: GRAPH_STALE_TIME_MS,
      };
    }),
  });

  const expansionSlices = useStableArray(expansionResults.map((result) => result.data));

  const merged = React.useMemo(
    () => mergeResponses([baseQuery.data, ...expansionSlices]),
    [baseQuery.data, expansionSlices],
  );

  const isFetching =
    baseQuery.isFetching || expansionResults.some((result) => result.isFetching);

  /* ---- Selection-derived data ------------------------------------------ */

  const selectedNode = selectedNodeId === null ? null : merged.nodesById.get(selectedNodeId) ?? null;

  const neighbours = React.useMemo(() => {
    if (selectedNodeId === null) {
      return { dependents: [] as GraphNode[], dependencies: [] as GraphNode[] };
    }
    const dependents: GraphNode[] = [];
    const dependencies: GraphNode[] = [];
    for (const edge of merged.edges) {
      // Edges run dependent -> dependency.
      if (edge.target === selectedNodeId) {
        const node = merged.nodesById.get(edge.source);
        if (node !== undefined) {
          dependents.push(node);
        }
      } else if (edge.source === selectedNodeId) {
        const node = merged.nodesById.get(edge.target);
        if (node !== undefined) {
          dependencies.push(node);
        }
      }
    }
    return { dependents, dependencies };
  }, [merged, selectedNodeId]);

  /* ---- Handlers -------------------------------------------------------- */

  // Full-screen graph. The dependency graph is the one view where the page chrome
  // costs more than it gives: 11k symbols in a 400px-tall box is unreadable. Rendering
  // the whole page fixed to the viewport hands that space to the canvas, which is
  // already `flex-1`, without the browser Fullscreen API -- that drops out of the tab
  // and takes the app's own header with it.
  const [expanded, setExpanded] = React.useState(false);

  React.useEffect(() => {
    if (!expanded) return undefined;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") setExpanded(false);
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
    };
  }, [expanded]);

  const handleSelectFromList = React.useCallback(
    (nodeId: string) => {
      selectNode(nodeId);
      canvasRef.current?.centerOnNode(nodeId);
    },
    [selectNode],
  );

  const handleFocusSymbol = React.useCallback(
    (qualifiedName: string) => {
      // A symbol outside the current slice cannot be shown without a new walk, so this
      // re-roots rather than selects.
      setRoot(qualifiedName);
      selectNode(null);
      clearHighlight();
    },
    [clearHighlight, selectNode, setRoot],
  );

  const handleOpenSymbol = React.useCallback(
    (nodeId: string, qualifiedName: string) => {
      if (merged.nodesById.has(nodeId)) {
        handleSelectFromList(nodeId);
        return;
      }
      handleFocusSymbol(qualifiedName);
    },
    [handleFocusSymbol, handleSelectFromList, merged.nodesById],
  );

  const handleHighlightCycle = React.useCallback(
    (cycle: readonly string[] | null, key: string | null) => {
      if (cycle === null || key === null) {
        clearHighlight();
        return;
      }
      setHighlight(cycle, key);
      const first = cycle[0];
      if (first !== undefined) {
        canvasRef.current?.centerOnNode(first);
      }
    },
    [clearHighlight, setHighlight],
  );

  const handleRefresh = React.useCallback(() => {
    void baseQuery.refetch();
    for (const result of expansionResults) {
      void result.refetch();
    }
  }, [baseQuery, expansionResults]);

  const handleFitView = React.useCallback(() => {
    canvasRef.current?.fitView();
  }, []);

  const handleExportPng = React.useCallback(() => {
    void canvasRef.current?.exportPng();
  }, []);

  const handleExportJson = React.useCallback(() => {
    canvasRef.current?.exportJson({
      repository: repository?.full_name,
      root: rootNodeId,
      truncated: merged.truncated,
      stats: merged.stats,
      cycles: merged.cycles,
    });
  }, [merged, repository, rootNodeId]);

  /* ---- Escape clears the selection ------------------------------------ */

  React.useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key !== "Escape") {
        return;
      }
      const target = event.target;
      if (
        target instanceof HTMLInputElement ||
        target instanceof HTMLTextAreaElement ||
        (target instanceof HTMLElement && target.isContentEditable)
      ) {
        return;
      }
      clearHighlight();
      selectNode(null);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [clearHighlight, selectNode]);

  /* ---- Guards ---------------------------------------------------------- */

  if (!hasRepository) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorState
          title="No repository in the address"
          description="This view needs a repository id in the URL."
        />
      </div>
    );
  }

  if (baseQuery.isLoading) {
    return <ArchitectureSkeleton />;
  }

  if (baseQuery.isError) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorState
          error={baseQuery.error}
          title="The dependency graph could not be loaded"
          onRetry={() => {
            void baseQuery.refetch();
          }}
        />
      </div>
    );
  }

  const isIndexed = (baseQuery.data?.stats?.indexed ?? 1) !== 0;

  if (!isIndexed) {
    return (
      <div className="p-4 sm:p-6">
        <EmptyState
          icon={Boxes}
          title="This repository has never been indexed"
          description="The dependency graph is built during an index pass over the default branch. Run one from the repository overview and this view fills in — along with the symbol index, the metrics and the impact analysis."
          action={
            <Button asChild>
              <Link to={repositorySectionPath(repositoryId, "")}>Go to the overview</Link>
            </Button>
          }
        />
      </div>
    );
  }

  if (merged.nodes.length === 0) {
    return (
      <div className="p-4 sm:p-6">
        <EmptyState
          icon={Network}
          title="No symbols in this slice"
          description={
            rootNodeId === null
              ? "The latest index found no symbols to draw. That happens when every file in the repository is in a language the analyzer does not parse yet."
              : `Nothing was found for the root “${truncateMiddle(rootNodeId, 60)}”. It may have been renamed since this slice was requested.`
          }
          action={
            rootNodeId === null ? undefined : (
              <Button
                onClick={() => {
                  setRoot(null);
                }}
              >
                Back to the whole repository
              </Button>
            )
          }
        />
      </div>
    );
  }

  /* ---- The screen ------------------------------------------------------ */

  return (
    <div
      className={cn(
        "flex h-full min-h-[38rem] flex-col gap-3 p-4",
        expanded && "fixed inset-0 z-50 h-screen min-h-0 overflow-hidden bg-background",
      )}
    >
      {/* Header ---------------------------------------------------------- */}
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h1 className="text-base font-semibold tracking-tight text-foreground">Architecture</h1>
          <p className="text-sm text-muted-foreground">
            {rootNodeId === null
              ? `The most connected ${formatNumber(merged.nodes.length)} symbols of the latest index, and the ${formatNumber(merged.edges.length)} relationships between them.`
              : `${formatNumber(merged.nodes.length)} symbols and ${formatNumber(merged.edges.length)} relationships around the selected root.`}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {rootNodeId === null ? null : (
            <Badge variant="outline" className="gap-1 py-1">
              <Crosshair className="size-3" aria-hidden="true" />
              <span className="max-w-[16rem] truncate font-mono" title={rootNodeId}>
                {truncateMiddle(rootNodeId, 36)}
              </span>
              <button
                type="button"
                aria-label="Clear the root and show the whole repository"
                onClick={() => {
                  setRoot(null);
                }}
                className="rounded transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <X className="size-3" aria-hidden="true" />
              </button>
            </Badge>
          )}
          {expansions.length === 0 ? null : (
            <Badge variant="secondary">
              {`${formatNumber(expansions.length)} expanded`}
            </Badge>
          )}
          <SimpleTooltip label="Search the graph. Escape clears the selection.">
            <span className="hidden items-center gap-1 text-[11px] text-muted-foreground sm:flex">
              <Kbd>/</Kbd> to search
            </span>
          </SimpleTooltip>
        </div>
      </header>

      {/* Search ---------------------------------------------------------- */}
      <GraphSearch
        repositoryId={repositoryId}
        nodes={merged.nodes}
        onSelectNode={handleSelectFromList}
        onFocusSymbol={handleFocusSymbol}
        className="w-full max-w-md"
      />

      {/* Controls -------------------------------------------------------- */}
      <GraphControls
        stats={merged.stats}
        truncated={merged.truncated}
        sliceNodeCount={merged.nodes.length}
        repositoryNodeCount={merged.stats?.total_nodes}
        isFetching={isFetching}
        onFitView={handleFitView}
        expanded={expanded}
        onToggleExpand={() => {
          setExpanded((open) => !open);
        }}
        onRefresh={handleRefresh}
        onExportPng={handleExportPng}
        onExportJson={handleExportJson}
        onResetRoot={() => {
          setRoot(null);
        }}
      />

      {/* Canvas + inspector ---------------------------------------------- */}
      <div className="flex min-h-0 flex-1 flex-col gap-3 lg:flex-row">
        <GraphCanvas
          ref={canvasRef}
          nodes={merged.nodes}
          edges={merged.edges}
          rootNodeId={rootNodeId}
          isFetching={isFetching}
          onExpandNode={expandNode}
          exportFileName={`${repository?.name ?? "repository"}-architecture`}
          className="min-h-[24rem] lg:min-h-0"
        >
          <Panel position="top-right" className="nopan nowheel">
            <GraphLegend />
          </Panel>
        </GraphCanvas>

        <div className="flex w-full shrink-0 flex-col gap-3 lg:w-[21rem] lg:overflow-y-auto">
          <NodeInspector
            repositoryId={repositoryId}
            node={selectedNode}
            dependents={neighbours.dependents}
            dependencies={neighbours.dependencies}
            onOpenSymbol={handleOpenSymbol}
            onExpandNode={expandNode}
            onClose={
              selectedNode === null
                ? undefined
                : () => {
                    selectNode(null);
                  }
            }
            className="min-h-[17rem] max-h-[32rem] lg:max-h-none lg:flex-1"
          />
          <CycleWarnings
            cycles={merged.cycles}
            nodesById={merged.nodesById}
            onHighlight={handleHighlightCycle}
            onSelectNode={handleSelectFromList}
            onRetry={() => {
              void baseQuery.refetch();
            }}
            className="shrink-0"
          />
        </div>
      </div>
    </div>
  );
}
