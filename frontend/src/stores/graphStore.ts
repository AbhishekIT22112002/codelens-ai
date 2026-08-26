/**
 * View state for the architecture explorer — and **only** view state.
 *
 * ## The separation is deliberate
 *
 * The graph *data* lives in TanStack Query, keyed by
 * `queryKeys.repositories.graph(repoId, params)`. It is server state: fetched, cached,
 * deduplicated, invalidated when a new index lands, and shared with every other view that
 * asks for the same slice. Copying it into Zustand would give it a second, staler home and
 * a synchronisation problem nobody wants to own.
 *
 * What lives here is the part of the screen that is *not* an answer from the server: which
 * node the reader clicked, how deep they dragged the slider, which relationship types they
 * turned off, whether focus mode is on. None of it is derivable from the response, and all
 * of it must survive a refetch — dragging the depth slider must not clear the selection.
 *
 * The one place the two meet is the query *parameters*: {@link useGraphQueryParams} turns
 * this store's depth / types / direction / root into the `GraphParams` the page hands to
 * `useGraph`. That is the whole contract between them.
 *
 * ## Not persisted
 *
 * A remembered selection pointing at a symbol that no longer exists after a re-index is
 * worse than a clean canvas, so nothing here is written to storage. Chrome-level
 * preferences belong in `uiStore`.
 *
 * @example
 * const selectedId = useSelectedNodeId();
 * const selectNode = useGraphStore((state) => state.selectNode);
 */

import { create } from "zustand";

import { RELATIONSHIP_TYPES, type RelationshipTypeValue } from "@/lib/constants";
import { LAYOUT_MODES, type LayoutMode } from "@/lib/graph-layout";
import type { GraphDirection, GraphParams } from "@/types";

/* ========================================================================== */
/* Bounds                                                                     */
/* ========================================================================== */

/** Shallowest walk the depth control offers. */
export const MIN_GRAPH_DEPTH = 1;

/**
 * Deepest walk the depth control offers.
 *
 * The API accepts up to 10, but past six hops a repository-wide slice is a hairball that
 * hits the node cap on every query — so the control stops where the picture stops being
 * readable rather than where the server stops answering.
 */
export const MAX_GRAPH_DEPTH = 6;

/** Depth a fresh explorer opens at: enough to see structure, cheap enough to be instant. */
export const DEFAULT_GRAPH_DEPTH = 2;

/** Symbol nodes requested per query. The API caps this at 5000. */
export const DEFAULT_GRAPH_LIMIT = 500;

/**
 * How many expanded neighbourhoods are kept.
 *
 * Each one is its own query, so this is a hard bound on the fan-out of a double-click
 * spree. The oldest expansion is dropped, which matches how the reader is working —
 * outward from where they started.
 */
export const MAX_EXPANSIONS = 6;

/** Relationship types a fresh explorer draws. */
export const DEFAULT_RELATIONSHIP_TYPES: readonly RelationshipTypeValue[] = RELATIONSHIP_TYPES;

/* ========================================================================== */
/* Helpers                                                                    */
/* ========================================================================== */

/** Clamp a requested depth into the range the control offers. */
export function clampDepth(depth: number): number {
  if (!Number.isFinite(depth)) {
    return DEFAULT_GRAPH_DEPTH;
  }
  return Math.min(MAX_GRAPH_DEPTH, Math.max(MIN_GRAPH_DEPTH, Math.round(depth)));
}

/**
 * Put relationship types back into canonical order.
 *
 * The order the reader clicked the toggles in is not information, but it *would* change
 * the query key and cause a refetch of an identical slice. Sorting into
 * {@link RELATIONSHIP_TYPES} order makes the same set always hash the same way.
 */
export function canonicalRelationshipTypes(
  types: Iterable<RelationshipTypeValue>,
): RelationshipTypeValue[] {
  const wanted = new Set(types);
  return RELATIONSHIP_TYPES.filter((type) => wanted.has(type));
}

/** An empty highlight set, shared so an unhighlighted store never re-renders subscribers. */
const NO_HIGHLIGHT: ReadonlySet<string> = new Set<string>();

/* ========================================================================== */
/* State                                                                      */
/* ========================================================================== */

export interface GraphState {
  /* -- What the reader is looking at ------------------------------------- */

  /**
   * Traversal root: a node id (`path::Qualified.name`), a qualified name, or `null` for
   * "the most connected slice of the whole repository".
   */
  rootNodeId: string | null;
  /**
   * Roots the reader double-clicked to expand, oldest first, at most
   * {@link MAX_EXPANSIONS}. The page fetches a one-hop slice per entry and merges them.
   */
  expansions: readonly string[];

  /* -- Selection and emphasis -------------------------------------------- */

  /** The inspected node, or `null`. Node ids, never symbol UUIDs. */
  selectedNodeId: string | null;
  /**
   * Nodes drawn with emphasis — currently a cycle the reader clicked in
   * {@link import("@/features/architecture/CycleWarnings").CycleWarnings}, or a search hit
   * that is off screen. A set rather than a list because membership is the only question
   * ever asked of it.
   */
  highlightedNodeIds: ReadonlySet<string>;
  /** Identifies the highlighted group, so the list that set it can show which row is live. */
  highlightSource: string | null;

  /* -- Query shape ------------------------------------------------------- */

  /** Hops to follow from `rootNodeId`, `1..6`. */
  depth: number;
  /** Relationship types to draw, in {@link RELATIONSHIP_TYPES} order. */
  relationshipTypes: readonly RelationshipTypeValue[];
  /** `"in"` = dependents, `"out"` = dependencies, `"both"` = the neighbourhood. */
  direction: GraphDirection;
  /** Add `file::path` nodes and their containment edges. */
  includeFiles: boolean;

  /* -- Presentation ------------------------------------------------------ */

  layoutMode: LayoutMode;
  /** Hide everything not reachable from the selection. */
  focusMode: boolean;

  /* -- Actions ----------------------------------------------------------- */

  selectNode: (nodeId: string | null) => void;
  setHighlight: (nodeIds: Iterable<string>, source?: string | null) => void;
  clearHighlight: () => void;

  setRoot: (nodeId: string | null) => void;
  /** Focus the graph on one node: it becomes the root, the selection and the only expansion. */
  focusOnNode: (nodeId: string) => void;
  expandNode: (nodeId: string) => void;
  collapseExpansions: () => void;

  setDepth: (depth: number) => void;
  toggleRelationshipType: (type: RelationshipTypeValue) => void;
  setRelationshipTypes: (types: Iterable<RelationshipTypeValue>) => void;
  resetRelationshipTypes: () => void;
  setDirection: (direction: GraphDirection) => void;
  setIncludeFiles: (includeFiles: boolean) => void;

  setLayoutMode: (mode: LayoutMode) => void;
  setFocusMode: (focusMode: boolean) => void;
  toggleFocusMode: () => void;

  /** Back to a fresh explorer: whole-repository slice, nothing selected. */
  reset: () => void;
}

/** The state a `reset()` returns to, and the state a fresh store starts in. */
const INITIAL: Omit<
  GraphState,
  | "selectNode"
  | "setHighlight"
  | "clearHighlight"
  | "setRoot"
  | "focusOnNode"
  | "expandNode"
  | "collapseExpansions"
  | "setDepth"
  | "toggleRelationshipType"
  | "setRelationshipTypes"
  | "resetRelationshipTypes"
  | "setDirection"
  | "setIncludeFiles"
  | "setLayoutMode"
  | "setFocusMode"
  | "toggleFocusMode"
  | "reset"
> = {
  rootNodeId: null,
  expansions: [],
  selectedNodeId: null,
  highlightedNodeIds: NO_HIGHLIGHT,
  highlightSource: null,
  depth: DEFAULT_GRAPH_DEPTH,
  relationshipTypes: DEFAULT_RELATIONSHIP_TYPES,
  direction: "both",
  includeFiles: false,
  layoutMode: "layered",
  focusMode: false,
};

export const useGraphStore = create<GraphState>()((set, get) => ({
  ...INITIAL,

  selectNode: (nodeId) => {
    set({ selectedNodeId: nodeId });
    // Focus mode with nothing selected would blank the canvas, which reads as a bug rather
    // than as a mode. Turning it off is the only sane response to clearing the selection.
    if (nodeId === null && get().focusMode) {
      set({ focusMode: false });
    }
  },

  setHighlight: (nodeIds, source = null) => {
    set({ highlightedNodeIds: new Set(nodeIds), highlightSource: source });
  },

  clearHighlight: () => {
    set({ highlightedNodeIds: NO_HIGHLIGHT, highlightSource: null });
  },

  setRoot: (nodeId) => {
    // A new root invalidates the expansions hanging off the old one.
    set({ rootNodeId: nodeId, expansions: [] });
  },

  focusOnNode: (nodeId) => {
    set({ rootNodeId: nodeId, selectedNodeId: nodeId, expansions: [] });
  },

  expandNode: (nodeId) => {
    const { expansions } = get();
    if (expansions.includes(nodeId)) {
      return;
    }
    const next = [...expansions, nodeId];
    set({ expansions: next.slice(Math.max(0, next.length - MAX_EXPANSIONS)) });
  },

  collapseExpansions: () => {
    set({ expansions: [] });
  },

  setDepth: (depth) => {
    set({ depth: clampDepth(depth) });
  },

  toggleRelationshipType: (type) => {
    const current = get().relationshipTypes;
    const next = current.includes(type)
      ? current.filter((entry) => entry !== type)
      : canonicalRelationshipTypes([...current, type]);
    // Never let the reader filter every edge away: an edgeless canvas looks broken, and
    // "show me no relationships" is not a question anyone is asking.
    set({ relationshipTypes: next.length === 0 ? [type] : next });
  },

  setRelationshipTypes: (types) => {
    const next = canonicalRelationshipTypes(types);
    set({ relationshipTypes: next.length === 0 ? DEFAULT_RELATIONSHIP_TYPES : next });
  },

  resetRelationshipTypes: () => {
    set({ relationshipTypes: DEFAULT_RELATIONSHIP_TYPES });
  },

  setDirection: (direction) => {
    set({ direction });
  },

  setIncludeFiles: (includeFiles) => {
    set({ includeFiles });
  },

  setLayoutMode: (mode) => {
    set({ layoutMode: LAYOUT_MODES.includes(mode) ? mode : "layered" });
  },

  setFocusMode: (focusMode) => {
    // Focus mode needs something to focus on.
    set({ focusMode: focusMode && get().selectedNodeId !== null });
  },

  toggleFocusMode: () => {
    const { focusMode, selectedNodeId } = get();
    set({ focusMode: !focusMode && selectedNodeId !== null });
  },

  reset: () => {
    set({ ...INITIAL });
  },
}));

/* ========================================================================== */
/* Selectors                                                                  */
/* ========================================================================== */
//
// One value per hook. A selector returning a fresh object re-renders on every store write,
// because Zustand compares with `Object.is` — see the same note in `authStore.ts`.

/** The inspected node id, or `null`. */
export function useSelectedNodeId(): string | null {
  return useGraphStore((state) => state.selectedNodeId);
}

/** Nodes currently drawn with emphasis. */
export function useHighlightedNodeIds(): ReadonlySet<string> {
  return useGraphStore((state) => state.highlightedNodeIds);
}

/** Which list set the current highlight, for showing the live row. */
export function useHighlightSource(): string | null {
  return useGraphStore((state) => state.highlightSource);
}

/** Hops the walk follows. */
export function useGraphDepth(): number {
  return useGraphStore((state) => state.depth);
}

/** Relationship types being drawn. */
export function useRelationshipTypes(): readonly RelationshipTypeValue[] {
  return useGraphStore((state) => state.relationshipTypes);
}

/** The active layout. */
export function useLayoutMode(): LayoutMode {
  return useGraphStore((state) => state.layoutMode);
}

/** Whether unreachable nodes are hidden. */
export function useFocusMode(): boolean {
  return useGraphStore((state) => state.focusMode);
}

/** The traversal root, or `null` for the whole-repository slice. */
export function useGraphRoot(): string | null {
  return useGraphStore((state) => state.rootNodeId);
}

/** Roots the reader expanded by double-clicking. */
export function useGraphExpansions(): readonly string[] {
  return useGraphStore((state) => state.expansions);
}

/**
 * The `GraphParams` the current view state asks for.
 *
 * The bridge between this store and TanStack Query, and the reason `relationshipTypes` is
 * kept in canonical order: `queryKeys.repositories.graph` hashes these params, so an
 * unstable array order would refetch an identical slice.
 *
 * Memoised on the individual fields rather than on a params object, so the returned
 * reference is stable while nothing relevant has changed.
 */
export function useGraphQueryParams(limit: number = DEFAULT_GRAPH_LIMIT): GraphParams {
  const root = useGraphStore((state) => state.rootNodeId);
  const depth = useGraphStore((state) => state.depth);
  const types = useGraphStore((state) => state.relationshipTypes);
  const direction = useGraphStore((state) => state.direction);
  const includeFiles = useGraphStore((state) => state.includeFiles);

  return {
    ...(root === null ? {} : { root }),
    depth,
    types: [...types],
    direction,
    include_files: includeFiles,
    limit,
  };
}

/** Read the state outside React (event handlers, exports, tests). */
export function getGraphState(): GraphState {
  return useGraphStore.getState();
}

export default useGraphStore;
