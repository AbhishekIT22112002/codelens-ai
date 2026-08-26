/**
 * The blast radius, drawn as concentric rings.
 *
 * One ring per hop from the root: the symbols on ring 1 call it directly, ring 2 calls those,
 * and so on out to the traversal depth. That is the shape of the answer the whole product is
 * built to give — *how far does this reach* — and a ring diagram says it in one glance in a way
 * a node-link graph does not, because the distance from the centre **is** the depth.
 *
 * Node colour carries what kind of fallout it is (an endpoint is somebody else's outage, a test
 * is somebody else's afternoon), and node size carries fan-in, so the symbols that would
 * propagate a break furthest are the largest dots on the ring.
 *
 * ## Layout comes from `lib/graph-layout.ts`
 *
 * `radialLayout` does the placement: it picks the root, walks the undirected graph for hop
 * counts, sizes each ring so its circumference fits its members, and orders them by the mean
 * angle of their already-placed neighbours so a subtree stays in one wedge. This component only
 * paints, and does two things to the result.
 *
 * 1. **Centres, not corners.** `LayoutPosition.x`/`y` are the node's top-left, so the dot's
 *    centre is `x + width / 2`.
 * 2. **Fit to the viewBox.** The helper works in px against real node boxes; the bounding box
 *    of its output is scaled into this SVG's square coordinate space, so the diagram is correct
 *    whatever radii the layout chose.
 *
 * The drawn rings are then measured back off the placed dots — the mean distance from the root
 * of every node at a given API depth — rather than recomputed from ring constants. The helper's
 * hop count is its own BFS over the edges it was handed, and the API's `depth` is a directed
 * walk, so the two can disagree by a hop; measuring guarantees a ring passes through the dots it
 * is labelling instead of floating between them.
 *
 * ## Accessibility
 *
 * The diagram is a redundant view: `ImpactedList` below it renders the same symbols as
 * keyboard-navigable rows with the same links. So the SVG is announced as a single image with a
 * summarising label, and clicking a dot is a mouse shortcut rather than the only way through.
 */

import * as React from "react";

import { formatNumber } from "@/lib/format";
import { radialLayout, type LayoutEdge, type LayoutNode } from "@/lib/graph-layout";
import { riskColor, riskLevelFromScore } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { GraphEdge, GraphNode } from "@/types";

/* ========================================================================== */
/* Geometry                                                                   */
/* ========================================================================== */

/** The SVG's own coordinate space. Square, so the rings stay circular at any width. */
const VIEWBOX = 560;
const CENTRE = VIEWBOX / 2;
/** Innermost ring radius and the gap per hop, in the layout's px space. */
const FIRST_RING = 90;
const RING_GAP = 78;
/** Padding left inside the viewBox so the outermost labels are not clipped. */
const VIEWBOX_PADDING = 56;
/** Symbols drawn per ring before the rest become a "+N more" note. */
const MAX_PER_RING = 26;
/** Hairlines beyond this many turn the picture to felt; the rings still read. */
const MAX_EDGES = 400;

/** A placed point in the SVG's coordinate space. */
interface Point {
  x: number;
  y: number;
}

/** Node radius from fan-in: 4px for a leaf, 10px for a hub. */
function nodeRadius(node: GraphNode): number {
  const fanIn = node.fan_in ?? 0;
  return Math.min(10, 4 + Math.sqrt(Math.max(0, fanIn)));
}

/**
 * The fallback layout: even angular distribution per ring, by the API's own depth.
 *
 * Used when the helper places nothing (an empty graph) or when a node comes back unplaced.
 * Each ring is rotated by half its own step relative to the one inside it, so spokes do not
 * line up into a grid that implies a relationship that is not there.
 */
function concentricRings(byDepth: ReadonlyMap<number, GraphNode[]>): Map<string, Point> {
  const positions = new Map<string, Point>();
  for (const [depth, nodes] of byDepth) {
    const radius = FIRST_RING + (depth - 1) * RING_GAP;
    const step = (Math.PI * 2) / Math.max(1, nodes.length);
    const offset = -Math.PI / 2 + (depth % 2 === 0 ? step / 2 : 0);
    nodes.forEach((node, index) => {
      const angle = offset + index * step;
      positions.set(node.id, {
        x: CENTRE + Math.cos(angle) * radius,
        y: CENTRE + Math.sin(angle) * radius,
      });
    });
  }
  return positions;
}

/** Scale an arbitrary coordinate space into the viewBox, keeping the aspect ratio. */
function fitToViewBox(positions: ReadonlyMap<string, Point>): Map<string, Point> {
  let minX = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;
  for (const { x, y } of positions.values()) {
    minX = Math.min(minX, x);
    maxX = Math.max(maxX, x);
    minY = Math.min(minY, y);
    maxY = Math.max(maxY, y);
  }
  const span = Math.max(maxX - minX, maxY - minY);
  // A degenerate span (one node, or every node stacked) has nothing to scale: centre it.
  const scale = span > 0.001 ? (VIEWBOX - VIEWBOX_PADDING * 2) / span : 1;
  const offsetX = CENTRE - ((minX + maxX) / 2) * scale;
  const offsetY = CENTRE - ((minY + maxY) / 2) * scale;

  const fitted = new Map<string, Point>();
  for (const [id, point] of positions) {
    fitted.set(id, { x: point.x * scale + offsetX, y: point.y * scale + offsetY });
  }
  return fitted;
}

/* ========================================================================== */
/* Colour                                                                     */
/* ========================================================================== */

/**
 * Fill colour for a node.
 *
 * Endpoints and tests are named categories; everything else is tinted by the node's own `risk`
 * (`0..100`) through the shared risk ramp, so the diagram and every badge in the product agree
 * about what "high" looks like.
 *
 * `GraphNode` carries no `is_test` flag, so test membership comes from the caller: the result's
 * own `tests` list, converted to canonical node ids. Guessing from the path would mislabel
 * production code that merely lives near a test.
 */
function nodeFill(node: GraphNode, isTest: boolean): string {
  if (node.type === "api_endpoint") {
    return "hsl(var(--chart-3))";
  }
  if (isTest) {
    return "hsl(var(--chart-2))";
  }
  return riskColor(riskLevelFromScore(node.risk ?? 0));
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

/** Props for {@link BlastRadiusVisual}. */
export interface BlastRadiusVisualProps {
  /** The traversal root — the symbol whose change is being considered. */
  root: GraphNode;
  /** Every reached symbol, each carrying its `depth`. */
  impacted: readonly GraphNode[];
  /** Edges of the impact sub-graph, drawn faintly when both ends are placed. */
  edges?: readonly GraphEdge[];
  /** The depth actually reached, so the outermost ring is labelled correctly. */
  maxDepth?: number;
  /**
   * Canonical ids (`"{file_path}::{qualified_name}"`) of the nodes that are tests.
   *
   * `GraphNode` has no `is_test`, so the caller supplies this from the result's `tests` list.
   */
  testNodeIds?: ReadonlySet<string>;
  /** Open a symbol in the code explorer. */
  onSelectNode?: (node: GraphNode) => void;
  className?: string;
}

const NO_TEST_IDS: ReadonlySet<string> = new Set<string>();

export function BlastRadiusVisual({
  root,
  impacted,
  edges,
  maxDepth,
  testNodeIds = NO_TEST_IDS,
  onSelectNode,
  className,
}: BlastRadiusVisualProps): React.JSX.Element {
  /* ---- Rings ---------------------------------------------------------- */

  const { rings, drawn, hiddenByDepth } = React.useMemo(() => {
    const byDepth = new Map<number, GraphNode[]>();
    for (const node of impacted) {
      if (node.id === root.id) {
        continue;
      }
      const depth = Math.max(1, node.depth ?? 1);
      const bucket = byDepth.get(depth);
      if (bucket === undefined) {
        byDepth.set(depth, [node]);
      } else {
        bucket.push(node);
      }
    }

    const hidden = new Map<number, number>();
    const trimmed = new Map<number, GraphNode[]>();
    const visible: GraphNode[] = [];
    for (const depth of [...byDepth.keys()].sort((left, right) => left - right)) {
      const bucket = byDepth.get(depth) ?? [];
      // Keep the widest-reaching symbols: they are the ones a reader would look for.
      const ordered = [...bucket].sort((left, right) => (right.fan_in ?? 0) - (left.fan_in ?? 0));
      const kept = ordered.slice(0, MAX_PER_RING);
      trimmed.set(depth, kept);
      visible.push(...kept);
      if (ordered.length > kept.length) {
        hidden.set(depth, ordered.length - kept.length);
      }
    }

    return { rings: trimmed, drawn: visible, hiddenByDepth: hidden };
  }, [impacted, root.id]);

  /* ---- Positions ------------------------------------------------------ */

  const positions = React.useMemo<ReadonlyMap<string, Point>>(() => {
    const fallback = (): Map<string, Point> => {
      const placed = concentricRings(rings);
      placed.set(root.id, { x: CENTRE, y: CENTRE });
      return placed;
    };

    if (drawn.length === 0) {
      return fallback();
    }

    const nodes: LayoutNode[] = [
      { id: root.id, width: 26, height: 26 },
      ...drawn.map((node) => ({
        id: node.id,
        width: nodeRadius(node) * 2,
        height: nodeRadius(node) * 2,
      })),
    ];
    const placeable = new Set(nodes.map((node) => node.id));
    const layoutEdges: LayoutEdge[] = (edges ?? [])
      .filter((edge) => placeable.has(edge.source) && placeable.has(edge.target))
      .map((edge) => ({ source: edge.source, target: edge.target }));

    const layout = radialLayout(nodes, layoutEdges, {
      rootId: root.id,
      innerRadius: FIRST_RING,
      ringGap: RING_GAP,
      // Both defaults are sized for the architecture view's node cards; these dots are two
      // orders of magnitude smaller, and the ring radii above are chosen to match them.
      nodeWidth: 20,
      nodeHeight: 20,
    });

    const centres = new Map<string, Point>();
    for (const node of nodes) {
      const placed = layout.positions.get(node.id);
      if (placed === undefined) {
        // A node the helper could not place would silently vanish from a diagram whose whole
        // job is completeness, so the whole layout is discarded rather than half-drawn.
        return fallback();
      }
      centres.set(node.id, { x: placed.x + placed.width / 2, y: placed.y + placed.height / 2 });
    }
    return fitToViewBox(centres);
  }, [drawn, edges, rings, root.id]);

  /* ---- Derived -------------------------------------------------------- */

  const depths = React.useMemo(
    () => [...rings.keys()].sort((left, right) => left - right),
    [rings],
  );
  const deepest = Math.max(maxDepth ?? 0, depths[depths.length - 1] ?? 0);
  const rootPosition = positions.get(root.id) ?? { x: CENTRE, y: CENTRE };

  /**
   * Drawn ring radius per depth: the mean distance of that depth's dots from the root.
   *
   * Measured rather than assumed — see the note at the top of the file.
   */
  const ringRadii = React.useMemo(() => {
    const radii = new Map<number, number>();
    for (const depth of depths) {
      const nodes = rings.get(depth) ?? [];
      let total = 0;
      let counted = 0;
      for (const node of nodes) {
        const point = positions.get(node.id);
        if (point === undefined) {
          continue;
        }
        total += Math.hypot(point.x - rootPosition.x, point.y - rootPosition.y);
        counted += 1;
      }
      if (counted > 0) {
        radii.set(depth, total / counted);
      }
    }
    return radii;
  }, [depths, positions, rings, rootPosition.x, rootPosition.y]);

  const visibleEdges = React.useMemo(
    () =>
      (edges ?? [])
        .filter((edge) => positions.has(edge.source) && positions.has(edge.target))
        .slice(0, MAX_EDGES),
    [edges, positions],
  );

  const totalHidden = React.useMemo(
    () => [...hiddenByDepth.values()].reduce((sum, count) => sum + count, 0),
    [hiddenByDepth],
  );

  if (drawn.length === 0) {
    return (
      <div
        className={cn(
          "flex min-h-48 flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-border bg-card/40 p-6 text-center",
          className,
        )}
      >
        <p className="text-sm font-medium text-foreground">Nothing depends on this symbol</p>
        <p className="max-w-sm text-xs leading-relaxed text-muted-foreground">
          The traversal found no callers within {formatNumber(Math.max(1, maxDepth ?? 1))} hops.
          A change here is contained — which is exactly what this diagram is for.
        </p>
      </div>
    );
  }

  const summary = `Blast radius of ${root.label}: ${formatNumber(drawn.length)} impacted symbols across ${formatNumber(depths.length)} rings, out to depth ${formatNumber(deepest)}.`;

  return (
    <figure className={cn("m-0 flex flex-col gap-2", className)}>
      <svg
        viewBox={`0 0 ${String(VIEWBOX)} ${String(VIEWBOX)}`}
        role="img"
        aria-label={summary}
        className="h-auto w-full max-w-2xl self-center"
      >
        <title>{summary}</title>

        {/* Rings ------------------------------------------------------- */}
        {depths.map((depth) => {
          const radius = ringRadii.get(depth);
          if (radius === undefined || radius < 1) {
            return null;
          }
          return (
            <g key={`ring-${String(depth)}`}>
              <circle
                cx={rootPosition.x}
                cy={rootPosition.y}
                r={radius}
                fill="none"
                stroke="hsl(var(--border))"
                strokeDasharray="2 5"
                strokeWidth={1}
              />
              <text
                x={rootPosition.x}
                y={rootPosition.y - radius - 5}
                textAnchor="middle"
                className="fill-muted-foreground font-mono"
                fontSize={9}
              >
                {depth === 1 ? "1 hop" : `${String(depth)} hops`}
              </text>
            </g>
          );
        })}

        {/* Edges ------------------------------------------------------- */}
        <g stroke="hsl(var(--muted-foreground))" strokeOpacity={0.22} strokeWidth={0.75}>
          {visibleEdges.map((edge) => {
            const from = positions.get(edge.source);
            const to = positions.get(edge.target);
            if (from === undefined || to === undefined) {
              return null;
            }
            return <line key={edge.id} x1={from.x} y1={from.y} x2={to.x} y2={to.y} />;
          })}
        </g>

        {/* Impacted nodes --------------------------------------------- */}
        <g>
          {depths.map((depth) =>
            (rings.get(depth) ?? []).map((node) => {
              const point = positions.get(node.id);
              if (point === undefined) {
                return null;
              }
              const interactive = onSelectNode !== undefined;
              return (
                <circle
                  key={node.id}
                  cx={point.x}
                  cy={point.y}
                  r={nodeRadius(node)}
                  fill={nodeFill(node, testNodeIds.has(node.id))}
                  fillOpacity={0.9}
                  stroke="hsl(var(--background))"
                  strokeWidth={1}
                  className={cn(interactive && "cursor-pointer")}
                  onClick={
                    interactive
                      ? () => {
                          onSelectNode(node);
                        }
                      : undefined
                  }
                >
                  <title>
                    {`${node.qualified_name}\n${node.file_path}\ndepth ${String(node.depth ?? depth)} · fan-in ${formatNumber(node.fan_in ?? 0)}`}
                  </title>
                </circle>
              );
            }),
          )}
        </g>

        {/* Root -------------------------------------------------------- */}
        <g>
          <circle
            cx={rootPosition.x}
            cy={rootPosition.y}
            r={13}
            fill="hsl(var(--primary))"
            stroke="hsl(var(--background))"
            strokeWidth={2}
          >
            <title>{`${root.qualified_name}\n${root.file_path}\nthe change under consideration`}</title>
          </circle>
          <text
            x={rootPosition.x}
            y={rootPosition.y + 28}
            textAnchor="middle"
            className="fill-foreground font-mono"
            fontSize={10}
          >
            {root.label}
          </text>
        </g>
      </svg>

      {/* Legend --------------------------------------------------------- */}
      <figcaption className="flex flex-wrap items-center justify-center gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
        <span className="flex items-center gap-1.5">
          <span aria-hidden="true" className="size-2 rounded-full bg-primary" />
          Root
        </span>
        <span className="flex items-center gap-1.5">
          <span aria-hidden="true" className="size-2 rounded-full bg-chart-3" />
          API endpoint
        </span>
        <span className="flex items-center gap-1.5">
          <span aria-hidden="true" className="size-2 rounded-full bg-chart-2" />
          Test
        </span>
        <span className="flex items-center gap-1.5">
          <span aria-hidden="true" className="size-2 rounded-full bg-risk-high" />
          Higher-risk symbol
        </span>
        <span>Dot size is fan-in.</span>
        {totalHidden > 0 ? (
          <span className="text-foreground">
            {formatNumber(totalHidden)} more not drawn — the lists below have all of them.
          </span>
        ) : null}
      </figcaption>
    </figure>
  );
}

export default BlastRadiusVisual;
