/**
 * A small, still picture of what this pull request reaches.
 *
 * ## Non-interactive on purpose
 *
 * This is a *preview*: panning, zooming, dragging and selection are all off, and the full
 * explorer is one link away. A card in a sidebar that steals the scroll wheel is a bug, and a
 * graph a reader can accidentally drag out of frame with no way to reset it is worse. The
 * canvas therefore renders once, fits its view, and stays put.
 *
 * ## Layout is local, and deliberately trivial
 *
 * `impact_graph` is a stored `GraphResponse` whose nodes already carry `depth` — hops from a
 * changed symbol — so the layout is a straight columns-by-depth arrangement: changed symbols
 * on the left, each ring of dependents to their right. No crossing minimisation, no force
 * simulation. At preview scale (≤ {@link DEFAULT_MAX_NODES} nodes) a reader is answering "how
 * far does this reach, and does it touch anything alarming?", and depth columns answer that
 * more directly than a prettier layout would. `lib/graph-layout.ts` exists for the interactive
 * explorer, where crossings actually matter; borrowing it here would couple this card to a
 * module owned by another screen for no gain. O(n) in nodes, O(e) in edges.
 *
 * ## Trimming says so
 *
 * Past the cap the shallowest, highest-risk nodes are kept — the ones a reviewer can still act
 * on — and the count of everything dropped is stated. A silently truncated graph is a lie
 * about blast radius, which is the one number this product must not get wrong.
 */

import {
  Background,
  BackgroundVariant,
  Handle,
  Position,
  ReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import { Maximize2, Network } from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import "@xyflow/react/dist/style.css";

import { EmptyState } from "@/components/common/EmptyState";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { RELATIONSHIP_COLORS, type RelationshipTypeValue } from "@/lib/constants";
import { formatNumber, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { GraphEdge, GraphNode, GraphResponse, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Tuning                                                                     */
/* -------------------------------------------------------------------------- */

/** Nodes a preview will draw before it starts trimming. */
export const DEFAULT_MAX_NODES = 40;

const NODE_WIDTH = 168;
const NODE_HEIGHT = 44;
const COLUMN_GAP = 92;
const ROW_GAP = 14;

/** How a node is tinted: the changed set, then rings of dependents by distance. */
type Tint = "changed" | "depth1" | "depth2" | "far";

function tintFor(node: GraphNode): Tint {
  if (node.is_changed === true) {
    return "changed";
  }
  const depth = node.depth ?? 0;
  if (depth <= 1) {
    return "depth1";
  }
  return depth === 2 ? "depth2" : "far";
}

/**
 * Tailwind classes per tint.
 *
 * The changed set is the primary accent; impacted nodes fade with distance so the eye reads
 * the ripple outward without a legend. All semantic tokens, so both themes work.
 */
const TINT_CLASSES: Record<Tint, string> = {
  changed: "border-primary bg-primary/15 text-foreground",
  depth1: "border-risk-high/40 bg-risk-high/10 text-foreground",
  depth2: "border-risk-medium/40 bg-risk-medium/10 text-foreground",
  far: "border-border bg-muted/60 text-muted-foreground",
};

const TINT_LEGEND: readonly { tint: Tint; label: string }[] = [
  { tint: "changed", label: "Changed" },
  { tint: "depth1", label: "1 hop" },
  { tint: "depth2", label: "2 hops" },
  { tint: "far", label: "3+ hops" },
];

/* -------------------------------------------------------------------------- */
/* Custom node                                                                */
/* -------------------------------------------------------------------------- */

/** Data carried on each React Flow node. Must be an index signature for xyflow's generics. */
interface ImpactNodeData extends Record<string, unknown> {
  label: string;
  file: string;
  tint: Tint;
  depth: number;
}

type ImpactNode = Node<ImpactNodeData, "impact">;

/**
 * A compact, non-interactive node card.
 *
 * Handles are required even with interaction off: React Flow anchors an edge to a handle, so a
 * custom node without them renders no edges at all.
 */
const ImpactNodeCard = React.memo(function ImpactNodeCard({
  data,
}: NodeProps<ImpactNode>): React.JSX.Element {
  return (
    <div
      className={cn(
        "flex h-full w-full flex-col justify-center overflow-hidden rounded-md border px-2 py-1",
        TINT_CLASSES[data.tint],
      )}
      title={`${data.label} · ${data.file}`}
    >
      <Handle type="target" position={Position.Left} isConnectable={false} className="!opacity-0" />
      <span className="truncate font-mono text-[11px] font-medium leading-tight">
        {data.label}
      </span>
      <span className="truncate text-[10px] leading-tight opacity-70">{data.file}</span>
      <Handle type="source" position={Position.Right} isConnectable={false} className="!opacity-0" />
    </div>
  );
});

/** Module-level: a new object here would remount every node on every render. */
const NODE_TYPES = { impact: ImpactNodeCard };

/* -------------------------------------------------------------------------- */
/* Payload narrowing                                                          */
/* -------------------------------------------------------------------------- */

/**
 * Narrow `PRAnalysis.impact_graph` to a {@link GraphResponse}.
 *
 * The field is typed `Record<string, unknown>` because the column is JSONB, but the producer
 * (`ImpactAnalysis.to_graph_payload`) dumps a real `GraphResponse`. This checks the two arrays
 * it needs rather than trusting the shape, so a legacy `{}` row renders the empty state instead
 * of throwing.
 */
function asGraph(payload: GraphResponse | Record<string, unknown> | null | undefined): {
  nodes: GraphNode[];
  edges: GraphEdge[];
} {
  if (payload === null || payload === undefined) {
    return { nodes: [], edges: [] };
  }
  const candidate = payload as GraphResponse;
  return {
    nodes: Array.isArray(candidate.nodes) ? candidate.nodes : [],
    edges: Array.isArray(candidate.edges) ? candidate.edges : [],
  };
}

/* -------------------------------------------------------------------------- */
/* Layout                                                                     */
/* -------------------------------------------------------------------------- */

interface LayoutResult {
  nodes: ImpactNode[];
  edges: Edge[];
  hidden: number;
  totalNodes: number;
}

/**
 * Columns by depth, rows within a column.
 *
 * 1. Rank nodes: changed first, then shallowest, then highest risk. Keep the first `maxNodes`.
 * 2. Bucket the survivors by `depth` and place each bucket in its own column, vertically
 *    centred so the picture reads as a ripple rather than a top-aligned list.
 * 3. Keep only the edges whose endpoints both survived — a dangling edge would draw to nowhere.
 */
function layout(
  allNodes: readonly GraphNode[],
  allEdges: readonly GraphEdge[],
  maxNodes: number,
): LayoutResult {
  const ranked = [...allNodes].sort((a, b) => {
    const changed = Number(b.is_changed === true) - Number(a.is_changed === true);
    if (changed !== 0) {
      return changed;
    }
    const byDepth = (a.depth ?? 0) - (b.depth ?? 0);
    if (byDepth !== 0) {
      return byDepth;
    }
    const byRisk = (b.risk ?? 0) - (a.risk ?? 0);
    return byRisk !== 0 ? byRisk : a.id.localeCompare(b.id);
  });

  const kept = ranked.slice(0, Math.max(1, maxNodes));
  const keptIds = new Set(kept.map((node) => node.id));

  const columns = new Map<number, GraphNode[]>();
  for (const node of kept) {
    const depth = Math.max(0, node.depth ?? 0);
    const column = columns.get(depth);
    if (column === undefined) {
      columns.set(depth, [node]);
    } else {
      column.push(node);
    }
  }

  const depths = [...columns.keys()].sort((a, b) => a - b);
  const tallest = depths.reduce((max, depth) => Math.max(max, columns.get(depth)?.length ?? 0), 0);
  const canvasHeight = tallest * (NODE_HEIGHT + ROW_GAP);

  const nodes: ImpactNode[] = [];
  depths.forEach((depth, columnIndex) => {
    const column = columns.get(depth) ?? [];
    const columnHeight = column.length * (NODE_HEIGHT + ROW_GAP);
    const offsetY = (canvasHeight - columnHeight) / 2;

    column.forEach((node, rowIndex) => {
      nodes.push({
        id: node.id,
        type: "impact",
        position: {
          x: columnIndex * (NODE_WIDTH + COLUMN_GAP),
          y: offsetY + rowIndex * (NODE_HEIGHT + ROW_GAP),
        },
        width: NODE_WIDTH,
        height: NODE_HEIGHT,
        draggable: false,
        selectable: false,
        connectable: false,
        focusable: false,
        data: {
          label: truncateMiddle(node.label === "" ? node.qualified_name : node.label, 22),
          file: truncateMiddle(node.file_path, 26),
          tint: tintFor(node),
          depth,
        },
      });
    });
  });

  const edges: Edge[] = allEdges
    .filter((edge) => keptIds.has(edge.source) && keptIds.has(edge.target))
    .map((edge) => {
      const style = RELATIONSHIP_COLORS[edge.type as RelationshipTypeValue];
      return {
        id: edge.id,
        source: edge.source,
        target: edge.target,
        selectable: false,
        focusable: false,
        style: {
          stroke: style?.stroke ?? "hsl(var(--muted-foreground))",
          strokeWidth: 1.25,
          ...(style?.dashed === true ? { strokeDasharray: "4 3" } : {}),
        },
      };
    });

  return {
    nodes,
    edges,
    hidden: Math.max(0, allNodes.length - kept.length),
    totalNodes: allNodes.length,
  };
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link ImpactGraphPreview}. */
export interface ImpactGraphPreviewProps {
  /**
   * `PRAnalysis.impact_graph` — a stored `GraphResponse`. Accepts the raw
   * `Record<string, unknown>` the type carries, and narrows it internally.
   */
  graph?: GraphResponse | Record<string, unknown> | null;
  /** Owning repository, for the "open full graph" link. */
  repositoryId: UUID;
  /** Nodes to draw before trimming. Default {@link DEFAULT_MAX_NODES}. */
  maxNodes?: number;
  /** Canvas height in pixels. Default `280`. */
  height?: number;
  /** Render a skeleton instead of the canvas. */
  isLoading?: boolean;
  className?: string;
}

export function ImpactGraphPreview({
  graph,
  repositoryId,
  maxNodes = DEFAULT_MAX_NODES,
  height = 280,
  isLoading = false,
  className,
}: ImpactGraphPreviewProps): React.JSX.Element {
  const { nodes, edges, hidden, totalNodes } = React.useMemo(() => {
    const parsed = asGraph(graph);
    return layout(parsed.nodes, parsed.edges, maxNodes);
  }, [graph, maxNodes]);

  const architectureHref = repositorySectionPath(repositoryId, "architecture");

  return (
    <Card className={cn("overflow-hidden", className)}>
      <CardHeader className="flex-row items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <CardTitle className="flex items-center gap-2">
            <Network className="size-4 text-muted-foreground" aria-hidden="true" />
            Impact graph
          </CardTitle>
          <CardDescription>
            {isLoading
              ? "Loading the traversal…"
              : totalNodes === 0
                ? "No graph was stored for this analysis."
                : `${formatNumber(nodes.length)} of ${formatNumber(totalNodes)} ${totalNodes === 1 ? "symbol" : "symbols"}, laid out by distance from the change.`}
          </CardDescription>
        </div>
        <Link
          to={architectureHref}
          className="inline-flex shrink-0 items-center gap-1.5 rounded text-xs font-medium text-primary transition-colors hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <Maximize2 className="size-3.5" aria-hidden="true" />
          Open full graph
        </Link>
      </CardHeader>

      <CardContent className="space-y-3">
        {isLoading ? (
          <div
            aria-busy="true"
            className="shimmer rounded-md bg-muted"
            style={{ height: `${String(height)}px` }}
          />
        ) : nodes.length === 0 ? (
          <EmptyState
            icon={Network}
            size="sm"
            title="Nothing to draw"
            description="This analysis stored no impact graph. It runs once the dependency walk has a changed symbol to start from."
          />
        ) : (
          <>
            <div
              className="overflow-hidden rounded-md border border-border bg-background"
              style={{ height: `${String(height)}px` }}
              role="img"
              aria-label={`Impact graph: ${formatNumber(nodes.length)} symbols, ${formatNumber(edges.length)} relationships, laid out in columns by distance from the change.`}
            >
              <ReactFlow
                nodes={nodes}
                edges={edges}
                nodeTypes={NODE_TYPES}
                fitView
                fitViewOptions={{ padding: 0.12 }}
                nodesDraggable={false}
                nodesConnectable={false}
                nodesFocusable={false}
                edgesFocusable={false}
                elementsSelectable={false}
                panOnDrag={false}
                panOnScroll={false}
                zoomOnScroll={false}
                zoomOnPinch={false}
                zoomOnDoubleClick={false}
                preventScrolling={false}
                proOptions={{ hideAttribution: true }}
                onlyRenderVisibleElements
              >
                <Background variant={BackgroundVariant.Dots} gap={16} size={1} />
              </ReactFlow>
            </div>

            {/* Legend + trimming notice ------------------------------- */}
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5">
              {TINT_LEGEND.map((entry) => (
                <span
                  key={entry.tint}
                  className="flex items-center gap-1.5 text-[11px] text-muted-foreground"
                >
                  <span
                    aria-hidden="true"
                    className={cn("size-2.5 rounded-sm border", TINT_CLASSES[entry.tint])}
                  />
                  {entry.label}
                </span>
              ))}
              {hidden > 0 ? (
                <Badge variant="outline" className="ml-auto">
                  {`${formatNumber(hidden)} more not shown`}
                </Badge>
              ) : null}
            </div>

            {hidden > 0 ? (
              <p className="text-xs leading-relaxed text-muted-foreground">
                {`This preview draws the ${formatNumber(nodes.length)} nearest, highest-risk symbols. Open the full graph to see the remaining ${formatNumber(hidden)}.`}
              </p>
            ) : null}
          </>
        )}
      </CardContent>
    </Card>
  );
}
ImpactGraphPreview.displayName = "ImpactGraphPreview";

export default ImpactGraphPreview;
