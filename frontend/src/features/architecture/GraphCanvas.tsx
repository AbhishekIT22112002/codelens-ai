/**
 * The architecture canvas: React Flow, custom nodes, and everything that has to be fast.
 *
 * ## What it owns, and what it does not
 *
 * It owns **geometry and rendering**: filtering by relationship type, focus mode, node
 * sizing, layout, and the React Flow tree. It owns no data fetching — the page hands it a
 * `GraphResponse`'s `nodes` and `edges` — and no view *preferences*, which live in
 * `stores/graphStore`. Reading the store here rather than taking twelve props is deliberate:
 * the controls, the legend and the inspector all write to the same state, and threading it
 * through the page would make every toggle a re-render of the whole screen.
 *
 * ## Encoding
 *
 * | Channel        | Means                                                          |
 * | -------------- | -------------------------------------------------------------- |
 * | node colour    | risk (`GraphNode.risk`, bucketed on the shared ramp)           |
 * | node size      | fan-in — how many things break if it changes                   |
 * | edge colour    | relationship type, from `RELATIONSHIP_COLORS`                  |
 * | edge dash      | relationship type: calls solid, imports dashed, tests dotted   |
 * | edge weight    | `extends` / `implements` are thicker — inheritance is heavier   |
 * | left bar       | the traversal root                                             |
 *
 * ## Staying responsive at a few hundred nodes
 *
 * - Every stage is a `useMemo` over the narrowest possible dependency list, so changing the
 *   selection does not re-run the layout, and re-running the layout does not rebuild edges.
 * - Node `data` objects are **reference-stable**: a per-id cache returns the previous object
 *   when every field compares equal, which is what makes `React.memo` on `SymbolNode`
 *   actually prevent a render. Without it, a fresh `data` object per render would re-render
 *   all 500 cards on every pan.
 * - `width` / `height` are set on each node, so React Flow never has to measure the DOM.
 * - `onlyRenderVisibleElements` switches on past {@link LARGE_GRAPH_THRESHOLD} nodes. It
 *   costs a viewport intersection test per pan frame, which is a loss on a small graph and a
 *   large win once the DOM is the bottleneck — hence the threshold rather than always-on.
 * - Dragging is preserved across selection changes by keeping hand-moved positions in a ref
 *   and clearing them only when the layout itself is recomputed.
 *
 * ## Export
 *
 * PNG export is drawn by hand onto a `<canvas>` rather than by rasterising the DOM: no
 * `html-to-image` is available (and adding a dependency is not on the table), and a
 * purpose-drawn diagram exports better than a screenshot anyway — it is resolution
 * independent, it drops the chrome, and it keeps the same colour encoding. JSON export is
 * the visible slice in the API's own snake_case shape, so it round-trips.
 */

import {
  applyNodeChanges,
  Background,
  BackgroundVariant,
  Controls,
  MiniMap,
  ReactFlow,
  type Edge,
  type NodeChange,
  type NodeMouseHandler,
  type NodeTypes,
  type ReactFlowInstance,
  type XYPosition,
} from "@xyflow/react";
import { Loader2, Network } from "lucide-react";
import * as React from "react";

import "@xyflow/react/dist/style.css";

import { EmptyState } from "@/components/common/EmptyState";
import {
  RELATIONSHIP_COLORS,
  RELATIONSHIP_TYPES,
  RISK_COLORS,
  type RelationshipTypeValue,
  type RiskLevelValue,
} from "@/lib/constants";
import { fileName as basename, directoryName, formatNumber, truncateMiddle } from "@/lib/format";
import { layoutGraph, reachableFrom, type LayoutEdge, type LayoutNode } from "@/lib/graph-layout";
import { riskLevelFromScore } from "@/lib/risk";
import { cn } from "@/lib/utils";
import { useGraphStore } from "@/stores/graphStore";
import type { GraphEdge, GraphNode } from "@/types";

import {
  FILE_NODE_API_TYPE,
  FILE_NODE_TYPE,
  FileNode,
  fileNodeSize,
  isFileNodeId,
  type FileFlowNode,
  type FileNodeData,
} from "./FileNode";
import {
  SYMBOL_NODE_HEIGHT,
  SYMBOL_NODE_TYPE,
  SYMBOL_NODE_WIDTH,
  SymbolNode,
  symbolNodeSize,
  type SymbolFlowNode,
  type SymbolNodeData,
} from "./SymbolNode";

/* -------------------------------------------------------------------------- */
/* Tuning                                                                     */
/* -------------------------------------------------------------------------- */

/** Above this many nodes, virtualise the canvas. See the note in the module docstring. */
export const LARGE_GRAPH_THRESHOLD = 120;

/** Longest label drawn on a card before it is elided in the middle. */
const MAX_LABEL_LENGTH = 26;

/** Longest file/directory line drawn on a card. */
const MAX_PATH_LENGTH = 30;

/** Zoom bounds. The floor is low enough that a 500-node slice fits on a laptop. */
const MIN_ZOOM = 0.05;
const MAX_ZOOM = 2.5;

/** Padding `fitView` leaves around the graph. */
const FIT_VIEW_PADDING = 0.16;

/** Stroke weight and dash pattern per relationship type. */
const EDGE_GEOMETRY: Record<RelationshipTypeValue, { width: number; dash?: string }> = {
  calls: { width: 1.5 },
  imports: { width: 1.25, dash: "6 4" },
  extends: { width: 2.5 },
  implements: { width: 2, dash: "6 4" },
  defines: { width: 1, dash: "1 4" },
  exposes: { width: 1.75 },
  uses: { width: 1.25, dash: "4 3" },
  tests: { width: 1.25, dash: "2 3" },
};

/** Fallback geometry for a relationship type the analyzer invented after this shipped. */
const UNKNOWN_EDGE_GEOMETRY = { width: 1.25, dash: "3 3" } as const;

/** Which relationship types the toggles can actually express. */
const KNOWN_RELATIONSHIP_TYPES: ReadonlySet<string> = new Set<string>(RELATIONSHIP_TYPES);

/** Edge shape per layout: orthogonal reads as flow, straight reads as radiation. */
const EDGE_SHAPE = {
  layered: "smoothstep",
  radial: "straight",
  grid: "default",
} as const;

/* -------------------------------------------------------------------------- */
/* Public contract                                                            */
/* -------------------------------------------------------------------------- */

/** Either kind of node the canvas draws. */
export type ArchitectureFlowNode = SymbolFlowNode | FileFlowNode;

/**
 * Imperative operations the toolbar needs and props cannot express.
 *
 * They all act on what is *currently drawn*, including hand-dragged positions, which is why
 * they live here rather than in the page: the page does not know where anything is.
 */
export interface GraphCanvasHandle {
  /** Zoom and pan so the whole graph fits. */
  fitView: () => void;
  /** Centre the viewport on one node without changing the zoom. */
  centerOnNode: (nodeId: string) => void;
  /** Download the visible slice as a PNG. Resolves `false` when there is nothing to draw. */
  exportPng: () => Promise<boolean>;
  /** Download the visible slice as JSON, merging `extra` into the envelope. */
  exportJson: (extra?: Record<string, unknown>) => boolean;
}

/** Props for {@link GraphCanvas}. */
export interface GraphCanvasProps {
  /** Nodes from the merged `GraphResponse`. */
  nodes: readonly GraphNode[];
  /** Edges from the merged `GraphResponse`. */
  edges: readonly GraphEdge[];
  /** The traversal root, marked with a left bar and used as the radial centre. */
  rootNodeId?: string | null;
  /** A refetch is in flight: show a chip, keep the current drawing. */
  isFetching?: boolean;
  /** Double-click on a node. The page turns this into a deeper fetch. */
  onExpandNode?: (nodeId: string) => void;
  /** Base name for exported files, without extension. */
  exportFileName?: string;
  /**
   * Rendered **inside** `<ReactFlow>`, so `<Panel>` children position themselves over the
   * canvas. This is how the controls and the legend get on screen.
   */
  children?: React.ReactNode;
  className?: string;
}

/* -------------------------------------------------------------------------- */
/* Reference-stable node data                                                 */
/* -------------------------------------------------------------------------- */

/** Shallow equality over the flat primitive records the node components take. */
function shallowEqual(a: Record<string, unknown>, b: Record<string, unknown>): boolean {
  const keys = Object.keys(a);
  if (keys.length !== Object.keys(b).length) {
    return false;
  }
  for (const key of keys) {
    if (a[key] !== b[key]) {
      return false;
    }
  }
  return true;
}

/**
 * Return the cached `data` object when nothing about it changed.
 *
 * The whole point of `React.memo` on the node components: React Flow passes `data` straight
 * through, so a fresh object is a guaranteed re-render.
 */
function stableData<T extends Record<string, unknown>>(
  cache: Map<string, Record<string, unknown>>,
  id: string,
  next: T,
): T {
  const previous = cache.get(id);
  if (previous !== undefined && shallowEqual(previous, next)) {
    return previous as T;
  }
  cache.set(id, next);
  return next;
}

/* -------------------------------------------------------------------------- */
/* Colour resolution (export only)                                            */
/* -------------------------------------------------------------------------- */

const CSS_VAR_PATTERN = /var\((--[a-z0-9-]+)\)/gi;

/**
 * Turn `"hsl(var(--risk-high))"` into `"hsl(0 72% 51%)"`.
 *
 * Needed only for `<canvas>`, which resolves neither custom properties nor Tailwind
 * classes. On screen the CSS variables do the work and the theme switches for free.
 */
function resolveCssColor(expression: string, styles: CSSStyleDeclaration): string {
  return expression.replace(CSS_VAR_PATTERN, (_full: string, name: string) => {
    const value = styles.getPropertyValue(name).trim();
    return value === "" ? "0 0% 50%" : value;
  });
}

/** `hsl(<triple> / <alpha>)` for a semantic token, for tinted fills on the export canvas. */
function tokenWithAlpha(token: string, alpha: number, styles: CSSStyleDeclaration): string {
  const triple = styles.getPropertyValue(token).trim();
  return triple === "" ? `hsl(0 0% 50% / ${String(alpha)})` : `hsl(${triple} / ${String(alpha)})`;
}

/* -------------------------------------------------------------------------- */
/* Derived-state helpers                                                      */
/* -------------------------------------------------------------------------- */

/** Whether a graph node is a file container rather than a symbol. */
function isFileNode(node: GraphNode): boolean {
  return node.type === FILE_NODE_API_TYPE || isFileNodeId(node.id);
}

/** A directory segment, or a filename suffix, that means "this is test code". */
const TEST_PATH_PATTERN = /(^|\/)(tests?|__tests__|spec|specs)(\/|$)|\.(test|spec)\./i;

/**
 * Whether a path looks like test code.
 *
 * `SymbolRead.is_test` exists, but `GraphNodeRead` does not carry it — so the canvas
 * infers it from the path in order to draw tests with a lighter weight. A false positive
 * only changes a font weight, which is the right blast radius for a guess.
 */
function looksLikeTest(path: string): boolean {
  return TEST_PATH_PATTERN.test(path);
}

/** The box a node will occupy. Fan-in comes from the API, or the visible in-degree. */
function boxFor(node: GraphNode, localFanIn: number): { width: number; height: number } {
  if (isFileNode(node)) {
    return fileNodeSize();
  }
  return symbolNodeSize(node.fan_in ?? localFanIn);
}

/** Stroke and dash for an edge type, falling back for values we do not know. */
function edgeGeometry(type: string): { width: number; dash?: string } {
  return EDGE_GEOMETRY[type as RelationshipTypeValue] ?? UNKNOWN_EDGE_GEOMETRY;
}

/** Edge colour for an edge type. */
function edgeStroke(type: string): string {
  return (
    RELATIONSHIP_COLORS[type as RelationshipTypeValue]?.stroke ?? "hsl(var(--muted-foreground))"
  );
}

/* -------------------------------------------------------------------------- */
/* Node types (module level — a new object would remount every node)          */
/* -------------------------------------------------------------------------- */

const NODE_TYPES: NodeTypes = {
  [SYMBOL_NODE_TYPE]: SymbolNode,
  [FILE_NODE_TYPE]: FileNode,
};

/** Minimap colour by risk, as a CSS-variable expression: it is applied as inline style. */
function miniMapNodeColor(node: ArchitectureFlowNode): string {
  if (node.type === FILE_NODE_TYPE) {
    return "hsl(var(--muted-foreground) / 0.4)";
  }
  const level = node.data.riskLevel;
  return RISK_COLORS[level].cssVar;
}

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

export const GraphCanvas = React.forwardRef<GraphCanvasHandle, GraphCanvasProps>(
  function GraphCanvas(
    {
      nodes,
      edges,
      rootNodeId = null,
      isFetching = false,
      onExpandNode,
      exportFileName = "architecture-graph",
      children,
      className,
    },
    ref,
  ): React.JSX.Element {
    /* ---- View state ---------------------------------------------------- */

    const layoutMode = useGraphStore((state) => state.layoutMode);
    const focusMode = useGraphStore((state) => state.focusMode);
    const selectedNodeId = useGraphStore((state) => state.selectedNodeId);
    const highlightedNodeIds = useGraphStore((state) => state.highlightedNodeIds);
    const relationshipTypes = useGraphStore((state) => state.relationshipTypes);
    const selectNode = useGraphStore((state) => state.selectNode);

    /* ---- 1. What is visible -------------------------------------------- */

    const visible = React.useMemo(() => {
      const allowed = new Set<string>(relationshipTypes);
      const byId = new Map<string, GraphNode>();
      for (const node of nodes) {
        byId.set(node.id, node);
      }

      // An edge whose type the toggles cannot express is always drawn: hiding data because
      // the UI has no switch for it would be a silent lie about the graph.
      const typed = edges.filter((edge) => {
        if (!byId.has(edge.source) || !byId.has(edge.target)) {
          return false;
        }
        const type = String(edge.type);
        return KNOWN_RELATIONSHIP_TYPES.has(type) ? allowed.has(type) : true;
      });

      let keptNodes: GraphNode[] = [...nodes];
      let keptEdges: GraphEdge[] = typed;

      if (focusMode && selectedNodeId !== null && byId.has(selectedNodeId)) {
        const reachable = reachableFrom(
          nodes.map((node): LayoutNode => ({ id: node.id })),
          typed.map((edge): LayoutEdge => ({ source: edge.source, target: edge.target })),
          [selectedNodeId],
          { direction: "both" },
        );
        keptNodes = nodes.filter((node) => reachable.has(node.id));
        keptEdges = typed.filter(
          (edge) => reachable.has(edge.source) && reachable.has(edge.target),
        );
      }

      // Fan-in over what is on screen, used only when the API did not send one. Dependency
      // edges run dependent -> dependency, so a node's dependents are its in-edges.
      const localFanIn = new Map<string, number>();
      const localFanOut = new Map<string, number>();
      const definesCount = new Map<string, number>();
      for (const edge of keptEdges) {
        localFanIn.set(edge.target, (localFanIn.get(edge.target) ?? 0) + 1);
        localFanOut.set(edge.source, (localFanOut.get(edge.source) ?? 0) + 1);
        if (String(edge.type) === "defines" && isFileNodeId(edge.source)) {
          definesCount.set(edge.source, (definesCount.get(edge.source) ?? 0) + 1);
        }
      }

      return { nodes: keptNodes, edges: keptEdges, localFanIn, localFanOut, definesCount };
    }, [nodes, edges, relationshipTypes, focusMode, selectedNodeId]);

    /* ---- 2. Layout ----------------------------------------------------- */

    const layout = React.useMemo(() => {
      const layoutNodes = visible.nodes.map((node): LayoutNode => {
        const box = boxFor(node, visible.localFanIn.get(node.id) ?? 0);
        return { id: node.id, width: box.width, height: box.height };
      });
      const layoutEdges = visible.edges.map(
        (edge): LayoutEdge => ({ source: edge.source, target: edge.target }),
      );
      return layoutGraph(layoutMode, layoutNodes, layoutEdges, {
        rootId: rootNodeId,
        nodeWidth: SYMBOL_NODE_WIDTH,
        nodeHeight: SYMBOL_NODE_HEIGHT,
      });
    }, [visible, layoutMode, rootNodeId]);

    /* ---- 3. React Flow nodes ------------------------------------------- */

    // One cache for the lifetime of the canvas: `data` identity is what keeps the memoised
    // node components from re-rendering, so it must outlive every individual render.
    const dataCache = React.useRef(new Map<string, Record<string, unknown>>());

    const derivedNodes = React.useMemo(() => {
      const cache = dataCache.current;
      // The cache is per-canvas and only ever grows, so drop it when a long session of
      // expansions has made it bigger than any graph it will be asked about.
      if (cache.size > 4000) {
        cache.clear();
      }
      const result: ArchitectureFlowNode[] = [];

      for (const node of visible.nodes) {
        const placement = layout.positions.get(node.id);
        if (placement === undefined) {
          continue;
        }
        const isHighlighted = highlightedNodeIds.has(node.id);
        // With a highlight active, everything outside it recedes — that is what makes a
        // clicked cycle legible on a busy canvas.
        const isDimmed = highlightedNodeIds.size > 0 && !isHighlighted;
        const position: XYPosition = { x: placement.x, y: placement.y };

        if (isFileNode(node)) {
          const data: FileNodeData = {
            fileName: basename(node.file_path),
            directory: truncateMiddle(directoryName(node.file_path), MAX_PATH_LENGTH),
            filePath: node.file_path,
            language: node.language,
            symbolCount: visible.definesCount.get(node.id) ?? 0,
            isHighlighted,
            isDimmed,
          };
          result.push({
            id: node.id,
            type: FILE_NODE_TYPE,
            position,
            width: placement.width,
            height: placement.height,
            selected: node.id === selectedNodeId,
            ariaLabel: `File ${node.file_path}`,
            data: stableData(cache, node.id, data),
          });
          continue;
        }

        const fanIn = node.fan_in ?? visible.localFanIn.get(node.id) ?? 0;
        const fanOut = node.fan_out ?? visible.localFanOut.get(node.id) ?? 0;
        const label = node.label === "" ? node.qualified_name : node.label;
        const data: SymbolNodeData = {
          label: truncateMiddle(label, MAX_LABEL_LENGTH),
          qualifiedName: node.qualified_name,
          fileName: truncateMiddle(basename(node.file_path), MAX_PATH_LENGTH),
          filePath: node.file_path,
          symbolType: String(node.type),
          riskLevel: riskLevelFromScore(node.risk),
          fanIn,
          fanOut,
          isRoot: rootNodeId !== null && node.id === rootNodeId,
          isChanged: node.is_changed === true,
          isImpacted: node.is_impacted === true,
          isHighlighted,
          isDimmed,
          isTest: looksLikeTest(node.file_path),
        };
        result.push({
          id: node.id,
          type: SYMBOL_NODE_TYPE,
          position,
          width: placement.width,
          height: placement.height,
          selected: node.id === selectedNodeId,
          ariaLabel: `${String(node.type)} ${node.qualified_name} in ${node.file_path}, ${String(fanIn)} dependents, ${String(fanOut)} dependencies`,
          data: stableData(cache, node.id, data),
        });
      }

      return result;
    }, [visible, layout, highlightedNodeIds, selectedNodeId, rootNodeId]);

    /* ---- 4. React Flow edges ------------------------------------------- */

    const derivedEdges = React.useMemo(() => {
      const shape = EDGE_SHAPE[layoutMode];
      const hasSelection = selectedNodeId !== null;
      const hasHighlight = highlightedNodeIds.size > 0;

      return visible.edges.map((edge): Edge => {
        const type = String(edge.type);
        const geometry = edgeGeometry(type);
        const touchesSelection =
          hasSelection && (edge.source === selectedNodeId || edge.target === selectedNodeId);
        const insideHighlight =
          hasHighlight && highlightedNodeIds.has(edge.source) && highlightedNodeIds.has(edge.target);

        // Confidence below 1 means the resolver guessed at the call target; a fainter line
        // is the honest way to say so.
        const confidence = edge.confidence ?? 1;
        let opacity = 0.34 + 0.46 * Math.min(1, Math.max(0, confidence));
        if (touchesSelection || insideHighlight) {
          opacity = 1;
        } else if (hasHighlight || (hasSelection && !touchesSelection)) {
          opacity *= 0.35;
        }

        return {
          id: edge.id,
          source: edge.source,
          target: edge.target,
          type: shape,
          selectable: false,
          focusable: false,
          zIndex: touchesSelection || insideHighlight ? 2 : 0,
          ariaLabel: `${edge.source} ${type} ${edge.target}`,
          style: {
            stroke: edgeStroke(type),
            strokeWidth: touchesSelection || insideHighlight ? geometry.width + 0.75 : geometry.width,
            strokeDasharray: geometry.dash,
            opacity,
          },
        };
      });
    }, [visible, layoutMode, selectedNodeId, highlightedNodeIds]);

    /* ---- 5. Drag-preserving node state --------------------------------- */

    // Hand-moved positions survive a selection change but not a re-layout: once the layout
    // changes, the old coordinates mean nothing.
    const manualPositions = React.useRef(new Map<string, XYPosition>());
    const layoutSignature = `${layoutMode}|${String(layout.nodes.length)}|${String(layout.width)}x${String(layout.height)}`;

    React.useEffect(() => {
      manualPositions.current.clear();
    }, [layoutSignature]);

    // Seeded from the first derived set rather than from `[]`: React Flow's `fitView` prop
    // only fires on init, and initialising empty would fit an empty canvas and leave the real
    // graph off screen.
    const [flowNodes, setFlowNodes] = React.useState<ArchitectureFlowNode[]>(() => derivedNodes);

    React.useEffect(() => {
      const manual = manualPositions.current;
      setFlowNodes(
        manual.size === 0
          ? derivedNodes
          : derivedNodes.map((node) => {
              const moved = manual.get(node.id);
              return moved === undefined ? node : { ...node, position: moved };
            }),
      );
    }, [derivedNodes]);

    const handleNodesChange = React.useCallback((changes: NodeChange<ArchitectureFlowNode>[]) => {
      for (const change of changes) {
        if (change.type === "position" && change.position !== undefined) {
          manualPositions.current.set(change.id, change.position);
        }
      }
      setFlowNodes((previous) => applyNodeChanges(changes, previous));
    }, []);

    /* ---- 6. Interaction ------------------------------------------------ */

    const instanceRef = React.useRef<ReactFlowInstance<ArchitectureFlowNode, Edge> | null>(null);

    const handleInit = React.useCallback(
      (instance: ReactFlowInstance<ArchitectureFlowNode, Edge>) => {
        instanceRef.current = instance;
      },
      [],
    );

    const handleNodeClick = React.useCallback<NodeMouseHandler<ArchitectureFlowNode>>(
      (_event, node) => {
        selectNode(node.id);
      },
      [selectNode],
    );

    const handleNodeDoubleClick = React.useCallback<NodeMouseHandler<ArchitectureFlowNode>>(
      (_event, node) => {
        selectNode(node.id);
        onExpandNode?.(node.id);
      },
      [onExpandNode, selectNode],
    );

    const handlePaneClick = React.useCallback(() => {
      selectNode(null);
    }, [selectNode]);

    // Re-fit when the *shape* changes — a new root, a new depth, a different layout — but
    // never when only the selection did: that would yank the viewport out from under a reader
    // who has panned to where they were working. The first fit is the `fitView` prop's job.
    const hasFittedOnce = React.useRef(false);
    React.useEffect(() => {
      if (!hasFittedOnce.current) {
        hasFittedOnce.current = true;
        return undefined;
      }
      // One tick, so the new nodes are in React Flow's store before their bounds are measured.
      const timer = window.setTimeout(() => {
        void instanceRef.current?.fitView({ padding: FIT_VIEW_PADDING, duration: 220 });
      }, 0);
      return () => {
        window.clearTimeout(timer);
      };
    }, [layoutSignature]);

    /* ---- 7. Imperative handle ------------------------------------------ */

    const flowNodesRef = React.useRef<ArchitectureFlowNode[]>(flowNodes);
    flowNodesRef.current = flowNodes;
    const visibleRef = React.useRef(visible);
    visibleRef.current = visible;

    React.useImperativeHandle(
      ref,
      (): GraphCanvasHandle => ({
        fitView: () => {
          void instanceRef.current?.fitView({ padding: FIT_VIEW_PADDING, duration: 220 });
        },
        centerOnNode: (nodeId) => {
          const node = flowNodesRef.current.find((candidate) => candidate.id === nodeId);
          const instance = instanceRef.current;
          if (node === undefined || instance === null) {
            return;
          }
          instance.setCenter(
            node.position.x + (node.width ?? SYMBOL_NODE_WIDTH) / 2,
            node.position.y + (node.height ?? SYMBOL_NODE_HEIGHT) / 2,
            { zoom: Math.max(0.9, instance.getZoom()), duration: 260 },
          );
        },
        exportPng: () =>
          drawPng({
            nodes: flowNodesRef.current,
            edges: visibleRef.current.edges,
            fileName: exportFileName,
            layoutMode,
          }),
        exportJson: (extra) =>
          downloadJson(`${exportFileName}.json`, {
            generated_at: new Date().toISOString(),
            layout: layoutMode,
            node_count: visibleRef.current.nodes.length,
            edge_count: visibleRef.current.edges.length,
            nodes: visibleRef.current.nodes,
            edges: visibleRef.current.edges,
            ...extra,
          }),
      }),
      [exportFileName, layoutMode],
    );

    /* ---- 8. Render ------------------------------------------------------ */

    const isEmpty = visible.nodes.length === 0;
    const virtualise = flowNodes.length > LARGE_GRAPH_THRESHOLD;

    return (
      <div
        className={cn(
          "relative min-h-0 flex-1 overflow-hidden rounded-lg border border-border bg-background",
          className,
        )}
      >
        <p className="sr-only" aria-live="polite">
          {isEmpty
            ? "The dependency graph is empty."
            : `Dependency graph: ${formatNumber(visible.nodes.length)} nodes and ${formatNumber(visible.edges.length)} relationships, ${layoutMode} layout.`}
        </p>

        {isEmpty ? (
          <div className="flex h-full items-center justify-center p-6">
            <EmptyState
              icon={Network}
              size="sm"
              title="Nothing matches this view"
              description="Every node was filtered out. Widen the relationship types, raise the depth, or turn focus mode off."
            />
          </div>
        ) : (
          <ReactFlow
            nodes={flowNodes}
            edges={derivedEdges}
            nodeTypes={NODE_TYPES}
            onNodesChange={handleNodesChange}
            onInit={handleInit}
            onNodeClick={handleNodeClick}
            onNodeDoubleClick={handleNodeDoubleClick}
            onPaneClick={handlePaneClick}
            nodesDraggable
            nodesConnectable={false}
            nodesFocusable
            edgesFocusable={false}
            elementsSelectable
            selectNodesOnDrag={false}
            zoomOnDoubleClick={false}
            minZoom={MIN_ZOOM}
            maxZoom={MAX_ZOOM}
            fitView
            fitViewOptions={{ padding: FIT_VIEW_PADDING }}
            onlyRenderVisibleElements={virtualise}
            attributionPosition="bottom-center"
            deleteKeyCode={null}
            className="bg-background"
          >
            <Background variant={BackgroundVariant.Dots} gap={22} size={1} />
            <Controls
              showInteractive={false}
              position="bottom-left"
              fitViewOptions={{ padding: FIT_VIEW_PADDING }}
              aria-label="Zoom and fit the dependency graph"
            />
            <MiniMap
              position="bottom-right"
              pannable
              zoomable
              nodeColor={miniMapNodeColor}
              nodeStrokeWidth={2}
              ariaLabel="Dependency graph overview"
              className="!border !border-border !bg-card"
            />
            {children}
          </ReactFlow>
        )}

        {isFetching ? (
          <div
            className="pointer-events-none absolute left-1/2 top-3 z-10 flex -translate-x-1/2 items-center gap-2 rounded-full border border-border bg-card/95 px-3 py-1 text-xs text-muted-foreground shadow-panel"
            role="status"
          >
            <Loader2 className="size-3 animate-spin" aria-hidden="true" />
            Updating graph…
          </div>
        ) : null}
      </div>
    );
  },
);
GraphCanvas.displayName = "GraphCanvas";

/* -------------------------------------------------------------------------- */
/* Export: PNG                                                                */
/* -------------------------------------------------------------------------- */

/** Longest side of an exported PNG, in device pixels. */
const EXPORT_MAX_SIDE = 3600;

/** Whitespace around the drawing, in graph units. */
const EXPORT_PADDING = 56;

interface DrawPngInput {
  nodes: readonly ArchitectureFlowNode[];
  edges: readonly GraphEdge[];
  fileName: string;
  layoutMode: string;
}

/**
 * Draw the visible slice onto a canvas and download it.
 *
 * Not a DOM rasterisation: the same encoding is re-drawn with the 2D API, which keeps the
 * export sharp at any size and free of the toolbar, the minimap and the scrollbars. The
 * palette is read out of the live CSS variables, so the export matches whichever theme the
 * reader is in.
 */
async function drawPng(input: DrawPngInput): Promise<boolean> {
  const { nodes, edges, fileName, layoutMode } = input;
  if (nodes.length === 0 || typeof document === "undefined") {
    return false;
  }

  let minX = Number.POSITIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;
  for (const node of nodes) {
    const width = node.width ?? SYMBOL_NODE_WIDTH;
    const height = node.height ?? SYMBOL_NODE_HEIGHT;
    minX = Math.min(minX, node.position.x);
    minY = Math.min(minY, node.position.y);
    maxX = Math.max(maxX, node.position.x + width);
    maxY = Math.max(maxY, node.position.y + height);
  }

  const graphWidth = maxX - minX + EXPORT_PADDING * 2;
  const graphHeight = maxY - minY + EXPORT_PADDING * 2 + 28;
  const scale = Math.min(2, Math.max(0.4, EXPORT_MAX_SIDE / Math.max(graphWidth, graphHeight)));

  const canvas = document.createElement("canvas");
  canvas.width = Math.round(graphWidth * scale);
  canvas.height = Math.round(graphHeight * scale);
  const context = canvas.getContext("2d");
  if (context === null) {
    return false;
  }

  const styles = window.getComputedStyle(document.documentElement);
  const background = tokenWithAlpha("--background", 1, styles);
  const foreground = tokenWithAlpha("--foreground", 1, styles);
  const mutedForeground = tokenWithAlpha("--muted-foreground", 1, styles);
  const border = tokenWithAlpha("--border", 1, styles);

  context.scale(scale, scale);
  context.fillStyle = background;
  context.fillRect(0, 0, graphWidth, graphHeight);
  context.translate(EXPORT_PADDING - minX, EXPORT_PADDING - minY);

  /* -- Edges ------------------------------------------------------------- */

  const boxes = new Map<string, { x: number; y: number; width: number; height: number }>();
  for (const node of nodes) {
    boxes.set(node.id, {
      x: node.position.x,
      y: node.position.y,
      width: node.width ?? SYMBOL_NODE_WIDTH,
      height: node.height ?? SYMBOL_NODE_HEIGHT,
    });
  }

  for (const edge of edges) {
    const from = boxes.get(edge.source);
    const to = boxes.get(edge.target);
    if (from === undefined || to === undefined) {
      continue;
    }
    const type = String(edge.type);
    const geometry = edgeGeometry(type);
    const startX = from.x + from.width;
    const startY = from.y + from.height / 2;
    const endX = to.x;
    const endY = to.y + to.height / 2;
    const bend = Math.max(24, Math.abs(endX - startX) * 0.4);

    context.save();
    context.strokeStyle = resolveCssColor(edgeStroke(type), styles);
    context.lineWidth = geometry.width;
    context.globalAlpha = 0.8;
    context.setLineDash(
      geometry.dash === undefined ? [] : geometry.dash.split(" ").map((part) => Number(part)),
    );
    context.beginPath();
    context.moveTo(startX, startY);
    context.bezierCurveTo(startX + bend, startY, endX - bend, endY, endX, endY);
    context.stroke();

    // Arrowhead: the graph is directed and an undirected export would be wrong. The last
    // control point shares `endY`, so the curve arrives horizontally and the head needs no
    // rotation.
    context.setLineDash([]);
    context.fillStyle = resolveCssColor(edgeStroke(type), styles);
    context.beginPath();
    context.moveTo(endX, endY);
    context.lineTo(endX - 7, endY - 3.2);
    context.lineTo(endX - 7, endY + 3.2);
    context.closePath();
    context.fill();
    context.restore();
  }

  /* -- Nodes ------------------------------------------------------------- */

  for (const node of nodes) {
    const box = boxes.get(node.id);
    if (box === undefined) {
      continue;
    }
    let tint: string;
    let stroke: string;
    let dashed = false;
    let label: string;
    let detail: string;

    if (node.type === FILE_NODE_TYPE) {
      tint = tokenWithAlpha("--muted", 0.5, styles);
      stroke = border;
      dashed = true;
      label = node.data.fileName;
      detail = node.data.directory;
    } else {
      const level: RiskLevelValue = node.data.riskLevel;
      tint = tokenWithAlpha(riskToken(level), 0.12, styles);
      stroke = tokenWithAlpha(riskToken(level), 0.6, styles);
      label = node.data.label;
      detail = `${node.data.fileName}  ←${String(node.data.fanIn)} →${String(node.data.fanOut)}`;
    }

    context.save();
    context.beginPath();
    roundRect(context, box.x, box.y, box.width, box.height, 6);
    context.fillStyle = tint;
    context.fill();
    context.lineWidth = 1.25;
    context.strokeStyle = stroke;
    if (dashed) {
      context.setLineDash([4, 3]);
    }
    context.stroke();
    context.restore();

    context.save();
    context.beginPath();
    context.rect(box.x + 8, box.y, box.width - 16, box.height);
    context.clip();
    context.fillStyle = foreground;
    context.font = '600 12px "JetBrains Mono", ui-monospace, monospace';
    context.textBaseline = "middle";
    context.fillText(label, box.x + 9, box.y + box.height / 2 - 7);
    context.fillStyle = mutedForeground;
    context.font = '400 10px Inter, ui-sans-serif, system-ui, sans-serif';
    context.fillText(detail, box.x + 9, box.y + box.height / 2 + 8);
    context.restore();
  }

  /* -- Caption ----------------------------------------------------------- */

  context.fillStyle = mutedForeground;
  context.font = '400 11px Inter, ui-sans-serif, system-ui, sans-serif';
  context.textBaseline = "top";
  context.fillText(
    `CodeLens AI · ${String(nodes.length)} nodes · ${String(edges.length)} relationships · ${layoutMode} layout`,
    0,
    maxY - minY + 14,
  );

  const blob = await new Promise<Blob | null>((resolve) => {
    canvas.toBlob((result) => {
      resolve(result);
    }, "image/png");
  });
  if (blob === null) {
    return false;
  }
  download(blob, `${fileName}.png`);
  return true;
}

/** CSS variable name for a risk level, for the export palette. */
function riskToken(level: RiskLevelValue): string {
  return `--risk-${level}`;
}

/** `roundRect` with a fallback for engines that predate it. */
function roundRect(
  context: CanvasRenderingContext2D,
  x: number,
  y: number,
  width: number,
  height: number,
  radius: number,
): void {
  if (typeof context.roundRect === "function") {
    context.roundRect(x, y, width, height, radius);
    return;
  }
  context.moveTo(x + radius, y);
  context.arcTo(x + width, y, x + width, y + height, radius);
  context.arcTo(x + width, y + height, x, y + height, radius);
  context.arcTo(x, y + height, x, y, radius);
  context.arcTo(x, y, x + width, y, radius);
  context.closePath();
}

/* -------------------------------------------------------------------------- */
/* Export: JSON                                                               */
/* -------------------------------------------------------------------------- */

/** Serialise and download an object. Returns `false` when there is no DOM to do it in. */
function downloadJson(fileName: string, payload: Record<string, unknown>): boolean {
  if (typeof document === "undefined") {
    return false;
  }
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  download(blob, fileName);
  return true;
}

/** The one place a synthetic download happens. */
function download(blob: Blob, fileName: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = fileName;
  anchor.rel = "noopener";
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  // Revoked on the next tick: revoking synchronously can race the download in Safari.
  window.setTimeout(() => {
    URL.revokeObjectURL(url);
  }, 0);
}

export default GraphCanvas;
