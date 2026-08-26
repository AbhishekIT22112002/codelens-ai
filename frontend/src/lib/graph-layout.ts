/**
 * Graph layout: pure geometry for the architecture explorer.
 *
 * No dagre, no elk, no d3-force — none of them is in `package.json`, and none of them is
 * needed. What the explorer draws is a *dependency* graph: directed, mostly shallow, and
 * read left-to-right. A layered (Sugiyama-style) assignment answers the question a reader
 * actually has — "what depends on what, and how far does it reach" — better than a force
 * simulation, and it does so deterministically, which matters more than prettiness: the
 * same slice must look the same on every render, or a reader loses their place.
 *
 * Three layouts, one shape of answer:
 *
 * | Function                | Use it for                        | Cost                    |
 * | ----------------------- | --------------------------------- | ----------------------- |
 * | {@link layeredLayout}   | the default architecture view     | `O(V + E + s·(V log V + E))` |
 * | {@link radialLayout}    | blast radius around one root      | `O(V + E + V log V)`    |
 * | {@link gridLayout}      | fallback / "just show me the set"  | `O(V)`                  |
 *
 * `s` is the number of barycentre sweeps ({@link DEFAULT_SWEEPS}, a small constant), so
 * layered layout is effectively linearithmic. A 500-node slice — the API's default cap —
 * lays out in well under a frame.
 *
 * ## Coordinates
 *
 * Every function returns **top-left** corner positions, because that is what React Flow's
 * `node.position` means. Results are normalised so the bounding box starts at `(0, 0)`.
 *
 * ## Deliberately React-free
 *
 * Nothing here imports React, `@xyflow/react`, or anything from `@/types`. The input is
 * `{id, width?, height?}` and `{source, target}` and the output is numbers, so every
 * function is directly unit-testable and can be reused by the impact view, the PR preview
 * or a future SVG export without dragging a renderer along.
 */

/* ========================================================================== */
/* Inputs and outputs                                                         */
/* ========================================================================== */

/** The only thing a layout needs to know about a node. */
export interface LayoutNode {
  readonly id: string;
  /** Rendered width in px. Falls back to the layout's `nodeWidth`. */
  readonly width?: number;
  /** Rendered height in px. Falls back to the layout's `nodeHeight`. */
  readonly height?: number;
}

/** A directed edge. Endpoints that name an unknown node are ignored. */
export interface LayoutEdge {
  readonly source: string;
  readonly target: string;
}

/** Where one node ended up. `x`/`y` are the **top-left** corner. */
export interface LayoutPosition {
  readonly id: string;
  readonly x: number;
  readonly y: number;
  readonly width: number;
  readonly height: number;
  /**
   * Layer index — hops from the shallowest root of its component in
   * {@link layeredLayout}, ring index in {@link radialLayout}, row in {@link gridLayout}.
   */
  readonly layer: number;
  /** Position within the layer, `0`-based, left-to-right or top-to-bottom. */
  readonly order: number;
  /** Weakly-connected component index. Stable for a given input order. */
  readonly component: number;
}

/** The finished layout. */
export interface LayoutResult {
  /** Positions by node id — the lookup a renderer wants. */
  readonly positions: ReadonlyMap<string, LayoutPosition>;
  /** The same positions in draw order, so callers can iterate without the map. */
  readonly nodes: readonly LayoutPosition[];
  /** Bounding-box width, px. */
  readonly width: number;
  /** Bounding-box height, px. */
  readonly height: number;
  /** Number of layers / rings / rows used. */
  readonly layerCount: number;
  /** Number of weakly-connected components found. */
  readonly componentCount: number;
  /**
   * Edge crossings between adjacent layers — a quality score, not a constraint.
   * `0` for radial and grid layouts, where the measure is meaningless.
   */
  readonly crossings: number;
}

/** The layouts the explorer offers, in the order its switcher lists them. */
export const LAYOUT_MODES = ["layered", "radial", "grid"] as const;

/** Union of {@link LAYOUT_MODES}. */
export type LayoutMode = (typeof LAYOUT_MODES)[number];

/** Human labels for the layout switcher. */
export const LAYOUT_MODE_LABELS: Record<LayoutMode, string> = {
  layered: "Layered",
  radial: "Radial",
  grid: "Grid",
};

/** One-line explanation of each layout, for a tooltip. */
export const LAYOUT_MODE_HINTS: Record<LayoutMode, string> = {
  layered: "Dependency depth left to right. Best for reading direction of flow.",
  radial: "Selection at the centre, impact on rings by distance. Best for blast radius.",
  grid: "No structure, just the set. Fastest, and useful when the graph is a soup.",
};

/* ========================================================================== */
/* Defaults                                                                   */
/* ========================================================================== */

/** Default node box, matching the symbol card the explorer draws. */
export const DEFAULT_NODE_WIDTH = 208;

/** Default node box height. */
export const DEFAULT_NODE_HEIGHT = 56;

/** Gap between layers, along the reading axis. */
export const DEFAULT_LAYER_GAP = 104;

/** Gap between siblings within a layer. */
export const DEFAULT_ROW_GAP = 18;

/** Gap between two weakly-connected components. */
export const DEFAULT_COMPONENT_GAP = 72;

/** Barycentre sweeps. Four is where the crossing count stops improving materially. */
export const DEFAULT_SWEEPS = 4;

/** An empty result, so callers never branch on `undefined`. */
export const EMPTY_LAYOUT: LayoutResult = {
  positions: new Map<string, LayoutPosition>(),
  nodes: [],
  width: 0,
  height: 0,
  layerCount: 0,
  componentCount: 0,
  crossings: 0,
};

/* ========================================================================== */
/* Small safe-access helpers                                                  */
/* ========================================================================== */
//
// `noUncheckedIndexedAccess` makes every array read `T | undefined`. The code below always
// indexes with a value it derived from the same array's `length`, so these fallbacks are
// unreachable — they exist so the arithmetic stays readable without a `!` in sight.

function numAt(list: readonly number[], index: number): number {
  const value = list[index];
  return value === undefined ? 0 : value;
}

const NO_INDICES: readonly number[] = [];

function listAt(list: readonly (readonly number[])[], index: number): readonly number[] {
  const value = list[index];
  return value === undefined ? NO_INDICES : value;
}

function idAt(list: readonly string[], index: number): string {
  const value = list[index];
  return value === undefined ? "" : value;
}

/* ========================================================================== */
/* Compilation: ids -> dense indices                                          */
/* ========================================================================== */

/**
 * The graph in dense-index form.
 *
 * Every traversal below works on `number` indices rather than string ids: it turns the hot
 * loops into array reads instead of hash lookups, and it makes "have I seen this node"
 * a `boolean[]` rather than a `Set`.
 */
interface Compiled {
  readonly ids: readonly string[];
  readonly indexOf: ReadonlyMap<string, number>;
  readonly widths: readonly number[];
  readonly heights: readonly number[];
  readonly edgeSource: readonly number[];
  readonly edgeTarget: readonly number[];
  /** Node -> outgoing edge indices. */
  readonly outEdges: readonly (readonly number[])[];
  /** Node -> incoming edge indices. */
  readonly inEdges: readonly (readonly number[])[];
  /** Node -> neighbour node indices, ignoring direction. */
  readonly neighbours: readonly (readonly number[])[];
}

/**
 * Index the graph, dropping the three kinds of edge no layout can use: dangling endpoints,
 * self-loops (a cycle of one, which {@link findCycles} reports instead of drawing), and
 * exact duplicates. `O(V + E)`.
 */
function compile(
  nodes: readonly LayoutNode[],
  edges: readonly LayoutEdge[],
  nodeWidth: number,
  nodeHeight: number,
): Compiled {
  const ids: string[] = [];
  const indexOf = new Map<string, number>();
  const widths: number[] = [];
  const heights: number[] = [];

  for (const node of nodes) {
    if (indexOf.has(node.id)) {
      continue;
    }
    indexOf.set(node.id, ids.length);
    ids.push(node.id);
    widths.push(node.width !== undefined && node.width > 0 ? node.width : nodeWidth);
    heights.push(node.height !== undefined && node.height > 0 ? node.height : nodeHeight);
  }

  const edgeSource: number[] = [];
  const edgeTarget: number[] = [];
  const outEdges: number[][] = ids.map(() => []);
  const inEdges: number[][] = ids.map(() => []);
  const neighbours: number[][] = ids.map(() => []);
  const seen = new Set<string>();

  for (const edge of edges) {
    const source = indexOf.get(edge.source);
    const target = indexOf.get(edge.target);
    if (source === undefined || target === undefined || source === target) {
      continue;
    }
    const key = `${String(source)}>${String(target)}`;
    if (seen.has(key)) {
      continue;
    }
    seen.add(key);

    const edgeIndex = edgeSource.length;
    edgeSource.push(source);
    edgeTarget.push(target);
    listAsMutable(outEdges, source).push(edgeIndex);
    listAsMutable(inEdges, target).push(edgeIndex);
    listAsMutable(neighbours, source).push(target);
    listAsMutable(neighbours, target).push(source);
  }

  return { ids, indexOf, widths, heights, edgeSource, edgeTarget, outEdges, inEdges, neighbours };
}

/** `outEdges[i]` as a pushable array; see the note on the safe-access helpers. */
function listAsMutable(list: number[][], index: number): number[] {
  const value = list[index];
  if (value === undefined) {
    const created: number[] = [];
    list[index] = created;
    return created;
  }
  return value;
}

/* ========================================================================== */
/* Components, layering, ordering                                             */
/* ========================================================================== */

/**
 * Label every node with its weakly-connected component. `O(V + E)`.
 *
 * Weakly, not strongly: two symbols joined by any edge belong on the same picture whichever
 * way the arrow points.
 */
function findComponents(graph: Compiled): { of: number[]; members: number[][] } {
  const of = new Array<number>(graph.ids.length).fill(-1);
  const members: number[][] = [];

  for (let start = 0; start < graph.ids.length; start += 1) {
    if (numAt(of, start) !== -1) {
      continue;
    }
    const component = members.length;
    const group: number[] = [];
    const queue: number[] = [start];
    of[start] = component;

    while (queue.length > 0) {
      const current = queue.pop();
      if (current === undefined) {
        break;
      }
      group.push(current);
      for (const neighbour of listAt(graph.neighbours, current)) {
        if (numAt(of, neighbour) === -1) {
          of[neighbour] = component;
          queue.push(neighbour);
        }
      }
    }
    // Input order within a component, so the picture is stable across renders.
    group.sort((a, b) => a - b);
    members.push(group);
  }

  return { of, members };
}

/**
 * Find the edges that close a cycle, so the rest can be treated as a DAG. `O(V + E)`.
 *
 * One iterative depth-first pass with three colours: an edge into a node that is still
 * *grey* (on the current stack) is a back edge. Removing exactly those leaves an acyclic
 * subgraph — the standard Sugiyama step 1. Recursion is avoided on purpose: a 5000-node
 * import chain would blow the JS stack.
 */
function findBackEdges(graph: Compiled): Set<number> {
  const WHITE = 0;
  const GREY = 1;
  const BLACK = 2;
  const colour = new Array<number>(graph.ids.length).fill(WHITE);
  const backEdges = new Set<number>();
  const stackNode: number[] = [];
  const stackCursor: number[] = [];

  for (let root = 0; root < graph.ids.length; root += 1) {
    if (numAt(colour, root) !== WHITE) {
      continue;
    }
    colour[root] = GREY;
    stackNode.push(root);
    stackCursor.push(0);

    while (stackNode.length > 0) {
      const top = stackNode.length - 1;
      const node = numAt(stackNode, top);
      const outgoing = listAt(graph.outEdges, node);
      const cursor = numAt(stackCursor, top);

      if (cursor >= outgoing.length) {
        colour[node] = BLACK;
        stackNode.pop();
        stackCursor.pop();
        continue;
      }
      stackCursor[top] = cursor + 1;

      const edgeIndex = numAt(outgoing, cursor);
      const next = numAt(graph.edgeTarget, edgeIndex);
      const nextColour = numAt(colour, next);
      if (nextColour === WHITE) {
        colour[next] = GREY;
        stackNode.push(next);
        stackCursor.push(0);
      } else if (nextColour === GREY) {
        backEdges.add(edgeIndex);
      }
      // BLACK is a forward or cross edge: harmless, it still points "down" the DAG.
    }
  }

  return backEdges;
}

/**
 * Longest-path layering over the acyclic subgraph. `O(V + E)`.
 *
 * `layer[v] = 1 + max(layer[u])` over surviving incoming edges, computed in Kahn order so
 * each node is finalised after all its predecessors. Roots (no incoming edge) land on
 * layer 0, which is what makes the leftmost column read as "nothing depends on this".
 */
function assignLayers(graph: Compiled, backEdges: ReadonlySet<number>): number[] {
  const nodeCount = graph.ids.length;
  const layer = new Array<number>(nodeCount).fill(0);
  const indegree = new Array<number>(nodeCount).fill(0);

  for (let node = 0; node < nodeCount; node += 1) {
    let count = 0;
    for (const edgeIndex of listAt(graph.inEdges, node)) {
      if (!backEdges.has(edgeIndex)) {
        count += 1;
      }
    }
    indegree[node] = count;
  }

  const queue: number[] = [];
  for (let node = 0; node < nodeCount; node += 1) {
    if (numAt(indegree, node) === 0) {
      queue.push(node);
    }
  }

  let head = 0;
  while (head < queue.length) {
    const node = numAt(queue, head);
    head += 1;
    const nodeLayer = numAt(layer, node);
    for (const edgeIndex of listAt(graph.outEdges, node)) {
      if (backEdges.has(edgeIndex)) {
        continue;
      }
      const next = numAt(graph.edgeTarget, edgeIndex);
      if (numAt(layer, next) < nodeLayer + 1) {
        layer[next] = nodeLayer + 1;
      }
      const remaining = numAt(indegree, next) - 1;
      indegree[next] = remaining;
      if (remaining === 0) {
        queue.push(next);
      }
    }
  }

  return layer;
}

/**
 * Reduce crossings by repeated barycentre sweeps. `O(s·(V log V + E))`.
 *
 * Each downward sweep re-sorts layer `l` by the mean position of its predecessors in layer
 * `l - 1`; each upward sweep does the same against successors. A node with no neighbour in
 * the reference layer keeps its current position, so isolated nodes do not drift. The sort
 * is stable on the previous order, which makes the whole procedure deterministic.
 */
function orderLayers(
  graph: Compiled,
  layer: readonly number[],
  members: readonly number[],
  sweeps: number,
): number[][] {
  const layers: number[][] = [];
  for (const node of members) {
    const index = numAt(layer, node);
    while (layers.length <= index) {
      layers.push([]);
    }
    listAsMutable(layers, index).push(node);
  }

  const position = new Array<number>(graph.ids.length).fill(0);
  const writePositions = (bucket: readonly number[]): void => {
    bucket.forEach((node, index) => {
      position[node] = index;
    });
  };
  for (const bucket of layers) {
    writePositions(bucket);
  }

  const barycentre = (node: number, towardsPredecessors: boolean): number => {
    const edgeIndices = towardsPredecessors
      ? listAt(graph.inEdges, node)
      : listAt(graph.outEdges, node);
    const ownLayer = numAt(layer, node);
    const wanted = towardsPredecessors ? ownLayer - 1 : ownLayer + 1;

    let total = 0;
    let count = 0;
    for (const edgeIndex of edgeIndices) {
      const other = towardsPredecessors
        ? numAt(graph.edgeSource, edgeIndex)
        : numAt(graph.edgeTarget, edgeIndex);
      if (numAt(layer, other) !== wanted) {
        continue;
      }
      total += numAt(position, other);
      count += 1;
    }
    return count === 0 ? numAt(position, node) : total / count;
  };

  for (let sweep = 0; sweep < sweeps; sweep += 1) {
    const downwards = sweep % 2 === 0;
    const indices = layers.map((_, index) => index);
    if (!downwards) {
      indices.reverse();
    }

    for (const layerIndex of indices) {
      const bucket = listAsMutable(layers, layerIndex);
      const scored = bucket.map((node, order) => ({
        node,
        order,
        score: barycentre(node, downwards),
      }));
      scored.sort((a, b) => (a.score === b.score ? a.order - b.order : a.score - b.score));
      const reordered = scored.map((entry) => entry.node);
      layers[layerIndex] = reordered;
      // Only this layer moved, so only this layer's positions need rewriting — which keeps
      // a sweep O(V + E) rather than O(V·layers).
      writePositions(reordered);
    }
  }

  return layers;
}

/* ========================================================================== */
/* Layered layout                                                             */
/* ========================================================================== */

/** Options for {@link layeredLayout}. */
export interface LayeredLayoutOptions {
  /** Fallback node width for nodes that do not carry one. */
  nodeWidth?: number;
  /** Fallback node height. */
  nodeHeight?: number;
  /** Space between layers, along the reading axis. */
  layerGap?: number;
  /** Space between siblings inside a layer. */
  rowGap?: number;
  /** Space between two disconnected components. */
  componentGap?: number;
  /** `"horizontal"` puts layer 0 on the left (the default) — `"vertical"`, on top. */
  orientation?: "horizontal" | "vertical";
  /** Barycentre sweeps. `0` keeps the raw discovery order. */
  sweeps?: number;
}

/**
 * Sugiyama-style layered layout: the default architecture view.
 *
 * 1. **Index** the graph and drop unusable edges — `O(V + E)`.
 * 2. **Split** into weakly-connected components — `O(V + E)`.
 * 3. **Break cycles** by finding back edges with one DFS — `O(V + E)`.
 * 4. **Layer** by longest path from the roots, in Kahn order — `O(V + E)`.
 * 5. **Order** within each layer with `sweeps` barycentre passes — `O(s·(V log V + E))`.
 * 6. **Position** on a grid: one column (or row) per layer, sized by the widest node in
 *    it, each layer centred against the tallest one — `O(V)`.
 * 7. **Pack** components along the cross axis, then sweep single-node components into a
 *    compact block at the end — `O(V)`.
 *
 * Step 7 is the one non-obvious choice. Packing along the cross axis rather than the
 * reading axis keeps every component's layer 0 in the same column, so "depth" still means
 * one thing across the whole picture. And a real repository slice is mostly a big
 * component plus a long tail of orphans; giving each orphan its own band would produce a
 * mile-high canvas, so they get gathered into a block instead.
 *
 * ## A known property, not a bug
 *
 * Longest-path layering makes the picture as deep as the longest chain in it. On a graph
 * that is one long chain after back-edge removal — a densely cyclic slice degenerates into
 * exactly that — the result is hundreds of layers and a canvas thousands of screens wide.
 * That is a faithful drawing of a pathological graph, and the honest remedy is to narrow
 * the slice or switch to {@link gridLayout}, not to compress the depth axis and lie about
 * how far the dependencies run. Real dependency slices are shallow: measured layer counts
 * are single digits for a rooted walk and low tens for a whole-repository slice.
 *
 * @param nodes Nodes to place. Duplicate ids after the first are ignored.
 * @param edges Directed edges. Dangling endpoints, self-loops and duplicates are dropped.
 * @returns Top-left positions, normalised to start at `(0, 0)`.
 */
export function layeredLayout(
  nodes: readonly LayoutNode[],
  edges: readonly LayoutEdge[],
  options: LayeredLayoutOptions = {},
): LayoutResult {
  const nodeWidth = options.nodeWidth ?? DEFAULT_NODE_WIDTH;
  const nodeHeight = options.nodeHeight ?? DEFAULT_NODE_HEIGHT;
  const layerGap = options.layerGap ?? DEFAULT_LAYER_GAP;
  const rowGap = options.rowGap ?? DEFAULT_ROW_GAP;
  const componentGap = options.componentGap ?? DEFAULT_COMPONENT_GAP;
  const horizontal = (options.orientation ?? "horizontal") === "horizontal";
  const sweeps = Math.max(0, options.sweeps ?? DEFAULT_SWEEPS);

  const graph = compile(nodes, edges, nodeWidth, nodeHeight);
  if (graph.ids.length === 0) {
    return EMPTY_LAYOUT;
  }

  const components = findComponents(graph);
  const backEdges = findBackEdges(graph);
  const layer = assignLayers(graph, backEdges);

  /* -- Per-component bands ------------------------------------------------ */

  interface Band {
    readonly component: number;
    readonly layers: number[][];
    readonly mainSize: number;
    readonly crossSize: number;
  }

  const bands: Band[] = [];
  const singletons: number[] = [];

  components.members.forEach((group, component) => {
    if (group.length === 1) {
      const only = group[0];
      if (only !== undefined) {
        singletons.push(only);
      }
      return;
    }
    const layers = orderLayers(graph, layer, group, sweeps);

    // Main axis: one slot per layer, as wide as its widest node.
    let mainSize = 0;
    let crossSize = 0;
    layers.forEach((bucket, index) => {
      let slot = 0;
      let extent = 0;
      for (const node of bucket) {
        const along = horizontal ? numAt(graph.widths, node) : numAt(graph.heights, node);
        const across = horizontal ? numAt(graph.heights, node) : numAt(graph.widths, node);
        slot = Math.max(slot, along);
        extent += across;
      }
      extent += Math.max(0, bucket.length - 1) * rowGap;
      mainSize += slot + (index === layers.length - 1 ? 0 : layerGap);
      crossSize = Math.max(crossSize, extent);
    });

    bands.push({ component, layers, mainSize, crossSize });
  });

  /* -- Place ------------------------------------------------------------- */

  const positions: LayoutPosition[] = [];
  let crossCursor = 0;
  let usedMain = 0;
  let layerCount = 0;

  for (const band of bands) {
    let mainCursor = 0;
    band.layers.forEach((bucket, layerIndex) => {
      let slot = 0;
      let extent = 0;
      for (const node of bucket) {
        slot = Math.max(slot, horizontal ? numAt(graph.widths, node) : numAt(graph.heights, node));
        extent += horizontal ? numAt(graph.heights, node) : numAt(graph.widths, node);
      }
      extent += Math.max(0, bucket.length - 1) * rowGap;

      // Centre the layer against the band, so a wide layer does not make the narrow ones
      // look like a ragged left edge.
      let acrossCursor = crossCursor + (band.crossSize - extent) / 2;

      bucket.forEach((node, order) => {
        const width = numAt(graph.widths, node);
        const height = numAt(graph.heights, node);
        const along = horizontal ? width : height;
        const across = horizontal ? height : width;
        // Centre each node inside its layer slot, so mixed-width nodes stay aligned.
        const mainOffset = mainCursor + (slot - along) / 2;

        positions.push({
          id: idAt(graph.ids, node),
          x: horizontal ? mainOffset : acrossCursor,
          y: horizontal ? acrossCursor : mainOffset,
          width,
          height,
          layer: layerIndex,
          order,
          component: band.component,
        });
        acrossCursor += across + rowGap;
      });

      mainCursor += slot + layerGap;
      layerCount = Math.max(layerCount, layerIndex + 1);
    });

    usedMain = Math.max(usedMain, band.mainSize);
    crossCursor += band.crossSize + componentGap;
  }

  /* -- Orphans, gathered ------------------------------------------------- */

  if (singletons.length > 0) {
    const cellMain = horizontal ? nodeWidth : nodeHeight;
    const cellCross = horizontal ? nodeHeight : nodeWidth;
    const available = Math.max(usedMain, cellMain);
    const columns = Math.max(1, Math.floor((available + layerGap) / (cellMain + layerGap)));

    singletons.forEach((node, index) => {
      const column = index % columns;
      const row = Math.floor(index / columns);
      const width = numAt(graph.widths, node);
      const height = numAt(graph.heights, node);
      const mainOffset = column * (cellMain + layerGap);
      const crossOffset = crossCursor + row * (cellCross + rowGap);

      positions.push({
        id: idAt(graph.ids, node),
        x: horizontal ? mainOffset : crossOffset,
        y: horizontal ? crossOffset : mainOffset,
        width,
        height,
        layer: 0,
        order: index,
        component: numAt(components.of, node),
      });
    });
    layerCount = Math.max(layerCount, 1);
  }

  const normalised = normalise(positions);
  return {
    ...normalised,
    layerCount,
    componentCount: components.members.length,
    crossings: countCrossings(edges, normalised.positions),
  };
}

/* ========================================================================== */
/* Radial layout                                                              */
/* ========================================================================== */

/** Options for {@link radialLayout}. */
export interface RadialLayoutOptions {
  /** Centre of the rings. Defaults to the most-connected node. */
  rootId?: string | null;
  nodeWidth?: number;
  nodeHeight?: number;
  /** Radius of the first ring. */
  innerRadius?: number;
  /** Added radius per extra hop. */
  ringGap?: number;
  /** Where ring 1 starts, in radians. `-π/2` puts the first node straight up. */
  startAngle?: number;
}

/** Radius of the first ring, in px. */
export const DEFAULT_INNER_RADIUS = 220;

/** Extra radius per hop. */
export const DEFAULT_RING_GAP = 190;

/**
 * Concentric rings by distance from a root — the blast-radius picture.
 *
 * 1. Pick the root: the caller's `rootId`, or the node with the highest undirected degree
 *    when it is absent or unknown.
 * 2. Breadth-first over the *undirected* graph to get each node's hop count — `O(V + E)`.
 *    Undirected on purpose: a blast radius covers both what the root reaches and what
 *    reaches it, and the caller has already chosen a direction by asking the API for one.
 * 3. Size each ring so its circumference actually fits its members, then place them in an
 *    order sorted by the mean angle of their already-placed neighbours — `O(V log V)`.
 *    That barycentre sort is what keeps a subtree in one wedge instead of scattering it.
 * 4. Nodes the walk never reached get one extra ring outside the last, rather than being
 *    dropped: an unreachable node in a "blast radius" view is information.
 *
 * Total `O(V + E + V log V)`.
 */
export function radialLayout(
  nodes: readonly LayoutNode[],
  edges: readonly LayoutEdge[],
  options: RadialLayoutOptions = {},
): LayoutResult {
  const nodeWidth = options.nodeWidth ?? DEFAULT_NODE_WIDTH;
  const nodeHeight = options.nodeHeight ?? DEFAULT_NODE_HEIGHT;
  const innerRadius = options.innerRadius ?? DEFAULT_INNER_RADIUS;
  const ringGap = options.ringGap ?? DEFAULT_RING_GAP;
  const startAngle = options.startAngle ?? -Math.PI / 2;

  const graph = compile(nodes, edges, nodeWidth, nodeHeight);
  const nodeCount = graph.ids.length;
  if (nodeCount === 0) {
    return EMPTY_LAYOUT;
  }

  /* -- Root -------------------------------------------------------------- */

  let root = 0;
  const requested = options.rootId == null ? undefined : graph.indexOf.get(options.rootId);
  if (requested !== undefined) {
    root = requested;
  } else {
    let bestDegree = -1;
    for (let node = 0; node < nodeCount; node += 1) {
      const degree = listAt(graph.neighbours, node).length;
      if (degree > bestDegree) {
        bestDegree = degree;
        root = node;
      }
    }
  }

  /* -- Rings ------------------------------------------------------------- */

  const depth = new Array<number>(nodeCount).fill(-1);
  const rings: number[][] = [[root]];
  depth[root] = 0;
  const queue: number[] = [root];
  let head = 0;

  while (head < queue.length) {
    const node = numAt(queue, head);
    head += 1;
    const nextDepth = numAt(depth, node) + 1;
    for (const neighbour of listAt(graph.neighbours, node)) {
      if (numAt(depth, neighbour) !== -1) {
        continue;
      }
      depth[neighbour] = nextDepth;
      while (rings.length <= nextDepth) {
        rings.push([]);
      }
      listAsMutable(rings, nextDepth).push(neighbour);
      queue.push(neighbour);
    }
  }

  const unreachable: number[] = [];
  for (let node = 0; node < nodeCount; node += 1) {
    if (numAt(depth, node) === -1) {
      unreachable.push(node);
    }
  }
  if (unreachable.length > 0) {
    const orphanRing = rings.length;
    for (const node of unreachable) {
      depth[node] = orphanRing;
    }
    rings.push(unreachable);
  }

  /* -- Angles ------------------------------------------------------------ */

  const angle = new Array<number>(nodeCount).fill(startAngle);
  const positions: LayoutPosition[] = [];
  const diagonal = Math.hypot(nodeWidth, nodeHeight);

  rings.forEach((ring, ringIndex) => {
    if (ring.length === 0) {
      return;
    }
    if (ringIndex === 0) {
      const centre = ring[0];
      if (centre !== undefined) {
        positions.push({
          id: idAt(graph.ids, centre),
          x: -numAt(graph.widths, centre) / 2,
          y: -numAt(graph.heights, centre) / 2,
          width: numAt(graph.widths, centre),
          height: numAt(graph.heights, centre),
          layer: 0,
          order: 0,
          component: 0,
        });
      }
      return;
    }

    // Keep neighbours together: sort by the mean angle of the nodes already placed inside
    // this ring's own radius, falling back to input order for anything unattached.
    const scored = ring.map((node, order) => {
      let sumX = 0;
      let sumY = 0;
      let count = 0;
      for (const neighbour of listAt(graph.neighbours, node)) {
        if (numAt(depth, neighbour) >= ringIndex) {
          continue;
        }
        // Average the unit vectors, not the raw radians: angles wrap, vectors do not.
        sumX += Math.cos(numAt(angle, neighbour));
        sumY += Math.sin(numAt(angle, neighbour));
        count += 1;
      }
      const score = count === 0 ? Number.POSITIVE_INFINITY : Math.atan2(sumY, sumX);
      return { node, order, score };
    });
    scored.sort((a, b) => (a.score === b.score ? a.order - b.order : a.score - b.score));

    // A ring must be big enough that its members do not overlap; past that, respect the
    // caller's spacing.
    const circumference = ring.length * (diagonal + DEFAULT_ROW_GAP);
    const radius = Math.max(innerRadius + (ringIndex - 1) * ringGap, circumference / (2 * Math.PI));
    const step = (2 * Math.PI) / ring.length;
    const first = scored[0];
    const base =
      first !== undefined && Number.isFinite(first.score) ? first.score : startAngle;

    scored.forEach((entry, order) => {
      const theta = base + order * step;
      angle[entry.node] = theta;
      const width = numAt(graph.widths, entry.node);
      const height = numAt(graph.heights, entry.node);
      positions.push({
        id: idAt(graph.ids, entry.node),
        x: radius * Math.cos(theta) - width / 2,
        y: radius * Math.sin(theta) - height / 2,
        width,
        height,
        layer: ringIndex,
        order,
        component: 0,
      });
    });
  });

  const normalised = normalise(positions);
  return {
    ...normalised,
    layerCount: rings.length,
    componentCount: findComponents(graph).members.length,
    crossings: 0,
  };
}

/* ========================================================================== */
/* Grid layout                                                                */
/* ========================================================================== */

/** Options for {@link gridLayout}. */
export interface GridLayoutOptions {
  nodeWidth?: number;
  nodeHeight?: number;
  /** Horizontal gap between cells. */
  columnGap?: number;
  /** Vertical gap between cells. */
  rowGap?: number;
  /** Columns to use. Defaults to `ceil(sqrt(n))`, i.e. roughly square. */
  columns?: number;
}

/**
 * Row-major grid in input order — the honest fallback. `O(V)`.
 *
 * Useful for two real cases: a slice with no edges at all (where a layered layout degrades
 * to one long column anyway), and a hairball dense enough that structure is noise — a grid
 * at least lets a reader scan names.
 */
export function gridLayout(
  nodes: readonly LayoutNode[],
  options: GridLayoutOptions = {},
): LayoutResult {
  const nodeWidth = options.nodeWidth ?? DEFAULT_NODE_WIDTH;
  const nodeHeight = options.nodeHeight ?? DEFAULT_NODE_HEIGHT;
  const columnGap = options.columnGap ?? DEFAULT_ROW_GAP * 2;
  const rowGap = options.rowGap ?? DEFAULT_ROW_GAP;

  const unique: LayoutNode[] = [];
  const seen = new Set<string>();
  for (const node of nodes) {
    if (!seen.has(node.id)) {
      seen.add(node.id);
      unique.push(node);
    }
  }
  if (unique.length === 0) {
    return EMPTY_LAYOUT;
  }

  const columns = Math.max(1, options.columns ?? Math.ceil(Math.sqrt(unique.length)));
  const positions: LayoutPosition[] = unique.map((node, index) => {
    const column = index % columns;
    const row = Math.floor(index / columns);
    const width = node.width !== undefined && node.width > 0 ? node.width : nodeWidth;
    const height = node.height !== undefined && node.height > 0 ? node.height : nodeHeight;
    return {
      id: node.id,
      x: column * (nodeWidth + columnGap),
      y: row * (nodeHeight + rowGap),
      width,
      height,
      layer: row,
      order: column,
      component: 0,
    };
  });

  const normalised = normalise(positions);
  return {
    ...normalised,
    layerCount: Math.ceil(unique.length / columns),
    componentCount: 1,
    crossings: 0,
  };
}

/* ========================================================================== */
/* Dispatcher                                                                 */
/* ========================================================================== */

/** Every option any layout accepts, so a caller can keep one settings object. */
export type LayoutOptions = LayeredLayoutOptions & RadialLayoutOptions & GridLayoutOptions;

/**
 * Run the layout the view asked for.
 *
 * A `"radial"` request with no `rootId` still works — {@link radialLayout} falls back to
 * the most-connected node, which is the right centre for "show me this repository".
 */
export function layoutGraph(
  mode: LayoutMode,
  nodes: readonly LayoutNode[],
  edges: readonly LayoutEdge[],
  options: LayoutOptions = {},
): LayoutResult {
  switch (mode) {
    case "radial":
      return radialLayout(nodes, edges, options);
    case "grid":
      return gridLayout(nodes, options);
    case "layered":
      return layeredLayout(nodes, edges, options);
  }
}

/* ========================================================================== */
/* Analysis helpers                                                           */
/* ========================================================================== */

/** Which way {@link reachableFrom} walks. Mirrors the API's `direction` parameter. */
export type WalkDirection = "in" | "out" | "both";

/** Options for {@link reachableFrom}. */
export interface ReachabilityOptions {
  /** Hops to follow. Omit for unbounded. */
  maxDepth?: number;
  /** `"out"` = dependencies, `"in"` = dependents, `"both"` = the neighbourhood. */
  direction?: WalkDirection;
  /** Include the seeds themselves in the result. Default `true`. */
  includeSeeds?: boolean;
}

/**
 * Every node reachable from `seeds`. `O(V + E)`.
 *
 * This is what focus mode is built on: hide everything the selection cannot reach. The
 * default direction is `"both"`, because a reader who focuses on a symbol wants its whole
 * neighbourhood, not one half of it.
 */
export function reachableFrom(
  nodes: readonly LayoutNode[],
  edges: readonly LayoutEdge[],
  seeds: readonly string[],
  options: ReachabilityOptions = {},
): Set<string> {
  const direction = options.direction ?? "both";
  const includeSeeds = options.includeSeeds ?? true;
  const maxDepth = options.maxDepth ?? Number.POSITIVE_INFINITY;

  const graph = compile(nodes, edges, DEFAULT_NODE_WIDTH, DEFAULT_NODE_HEIGHT);
  const found = new Set<string>();
  if (graph.ids.length === 0) {
    return found;
  }

  const depth = new Array<number>(graph.ids.length).fill(-1);
  const queue: number[] = [];
  for (const seed of seeds) {
    const index = graph.indexOf.get(seed);
    if (index === undefined || numAt(depth, index) !== -1) {
      continue;
    }
    depth[index] = 0;
    queue.push(index);
    if (includeSeeds) {
      found.add(seed);
    }
  }

  let head = 0;
  while (head < queue.length) {
    const node = numAt(queue, head);
    head += 1;
    const nextDepth = numAt(depth, node) + 1;
    if (nextDepth > maxDepth) {
      continue;
    }

    const visit = (neighbour: number): void => {
      if (numAt(depth, neighbour) !== -1) {
        return;
      }
      depth[neighbour] = nextDepth;
      found.add(idAt(graph.ids, neighbour));
      queue.push(neighbour);
    };

    if (direction === "out" || direction === "both") {
      for (const edgeIndex of listAt(graph.outEdges, node)) {
        visit(numAt(graph.edgeTarget, edgeIndex));
      }
    }
    if (direction === "in" || direction === "both") {
      for (const edgeIndex of listAt(graph.inEdges, node)) {
        visit(numAt(graph.edgeSource, edgeIndex));
      }
    }
  }

  return found;
}

/** Options for {@link findCycles}. */
export interface FindCyclesOptions {
  /** Stop after this many rings. Default `50` — nobody reads more than that. */
  maxCycles?: number;
}

/**
 * One representative cycle per strongly-connected component. `O(V + E)`.
 *
 * Tarjan's algorithm, written iteratively so a deep import chain cannot overflow the
 * stack, then one bounded DFS inside each non-trivial component to turn it into a
 * printable ring. Self-loops are reported as a ring of one.
 *
 * The API already returns `cycles` on every graph slice; this exists for the slices it
 * does not cover — a merged view built from several expansions, where a cycle can appear
 * that neither response saw on its own.
 *
 * @returns Rings of node ids, each starting and ending at the same node conceptually but
 * listed once (`[a, b, c]` means `a → b → c → a`).
 */
export function findCycles(
  nodes: readonly LayoutNode[],
  edges: readonly LayoutEdge[],
  options: FindCyclesOptions = {},
): string[][] {
  const maxCycles = Math.max(0, options.maxCycles ?? 50);
  if (maxCycles === 0) {
    return [];
  }

  const known = new Set<string>();
  for (const node of nodes) {
    known.add(node.id);
  }

  const cycles: string[][] = [];
  const selfLoops = new Set<string>();
  for (const edge of edges) {
    if (edge.source === edge.target && known.has(edge.source)) {
      selfLoops.add(edge.source);
    }
  }
  for (const id of selfLoops) {
    if (cycles.length >= maxCycles) {
      return cycles;
    }
    cycles.push([id]);
  }

  const graph = compile(nodes, edges, DEFAULT_NODE_WIDTH, DEFAULT_NODE_HEIGHT);
  const nodeCount = graph.ids.length;
  if (nodeCount === 0) {
    return cycles;
  }

  const UNVISITED = -1;
  const index = new Array<number>(nodeCount).fill(UNVISITED);
  const lowLink = new Array<number>(nodeCount).fill(0);
  const onStack = new Array<boolean>(nodeCount).fill(false);
  const tarjanStack: number[] = [];
  const components: number[][] = [];
  let counter = 0;

  const frameNode: number[] = [];
  const frameCursor: number[] = [];

  for (let start = 0; start < nodeCount; start += 1) {
    if (numAt(index, start) !== UNVISITED) {
      continue;
    }
    frameNode.push(start);
    frameCursor.push(0);
    index[start] = counter;
    lowLink[start] = counter;
    counter += 1;
    tarjanStack.push(start);
    onStack[start] = true;

    while (frameNode.length > 0) {
      const top = frameNode.length - 1;
      const node = numAt(frameNode, top);
      const outgoing = listAt(graph.outEdges, node);
      const cursor = numAt(frameCursor, top);

      if (cursor < outgoing.length) {
        frameCursor[top] = cursor + 1;
        const next = numAt(graph.edgeTarget, numAt(outgoing, cursor));
        if (numAt(index, next) === UNVISITED) {
          index[next] = counter;
          lowLink[next] = counter;
          counter += 1;
          tarjanStack.push(next);
          onStack[next] = true;
          frameNode.push(next);
          frameCursor.push(0);
        } else if (onStack[next] === true) {
          lowLink[node] = Math.min(numAt(lowLink, node), numAt(index, next));
        }
        continue;
      }

      frameNode.pop();
      frameCursor.pop();
      const parentTop = frameNode.length - 1;
      if (parentTop >= 0) {
        const parent = numAt(frameNode, parentTop);
        lowLink[parent] = Math.min(numAt(lowLink, parent), numAt(lowLink, node));
      }

      if (numAt(lowLink, node) === numAt(index, node)) {
        const group: number[] = [];
        for (;;) {
          const member = tarjanStack.pop();
          if (member === undefined) {
            break;
          }
          onStack[member] = false;
          group.push(member);
          if (member === node) {
            break;
          }
        }
        components.push(group);
      }
    }
  }

  /* -- One ring per non-trivial component -------------------------------- */

  for (const group of components) {
    if (cycles.length >= maxCycles) {
      break;
    }
    if (group.length < 2) {
      continue;
    }
    const member = new Set(group);
    const first = group[0];
    if (first === undefined) {
      continue;
    }

    // Walk inside the component until a node repeats; the tail from that node is a ring.
    const path: number[] = [];
    const seenAt = new Map<number, number>();
    let current = first;
    for (;;) {
      const previous = seenAt.get(current);
      if (previous !== undefined) {
        cycles.push(path.slice(previous).map((node) => idAt(graph.ids, node)));
        break;
      }
      seenAt.set(current, path.length);
      path.push(current);

      let next: number | undefined;
      for (const edgeIndex of listAt(graph.outEdges, current)) {
        const candidate = numAt(graph.edgeTarget, edgeIndex);
        if (member.has(candidate)) {
          next = candidate;
          break;
        }
      }
      if (next === undefined) {
        break;
      }
      current = next;
    }
  }

  return cycles;
}

/**
 * Count edge crossings between adjacent layers of a finished layout. `O(E log E)`.
 *
 * A quality metric, exposed because it is the only objective way to check that the
 * barycentre sweeps in {@link layeredLayout} are earning their keep — a unit test can
 * assert that four sweeps cross less than zero sweeps on the same graph.
 *
 * Only edges whose endpoints sit in *neighbouring* layers of the *same* component are
 * counted: a long edge that spans three layers has no well-defined crossing count without
 * the dummy nodes a full Sugiyama implementation would insert, and inventing one would
 * make the metric lie.
 */
export function countCrossings(
  edges: readonly LayoutEdge[],
  positions: ReadonlyMap<string, LayoutPosition>,
): number {
  const buckets = new Map<string, { from: number; to: number }[]>();

  for (const edge of edges) {
    const source = positions.get(edge.source);
    const target = positions.get(edge.target);
    if (source === undefined || target === undefined) {
      continue;
    }
    if (source.component !== target.component || target.layer - source.layer !== 1) {
      continue;
    }
    const key = `${String(source.component)}:${String(source.layer)}`;
    const bucket = buckets.get(key);
    const pair = { from: source.order, to: target.order };
    if (bucket === undefined) {
      buckets.set(key, [pair]);
    } else {
      bucket.push(pair);
    }
  }

  let crossings = 0;
  for (const bucket of buckets.values()) {
    bucket.sort((a, b) => (a.from === b.from ? a.to - b.to : a.from - b.from));
    // Count inversions in the `to` sequence with a Fenwick tree: two edges cross exactly
    // when their endpoint order is inverted relative to their start order.
    let maxTo = 0;
    for (const pair of bucket) {
      maxTo = Math.max(maxTo, pair.to);
    }
    const tree = new Array<number>(maxTo + 2).fill(0);
    let seen = 0;
    for (const pair of bucket) {
      let position = pair.to + 1;
      let lessOrEqual = 0;
      while (position > 0) {
        lessOrEqual += numAt(tree, position);
        position -= position & -position;
      }
      crossings += seen - lessOrEqual;
      seen += 1;

      position = pair.to + 1;
      while (position < tree.length) {
        tree[position] = numAt(tree, position) + 1;
        position += position & -position;
      }
    }
  }

  return crossings;
}

/* ========================================================================== */
/* Normalisation                                                              */
/* ========================================================================== */

/** Shift a placement so its bounding box starts at `(0, 0)` and measure it. */
function normalise(placed: readonly LayoutPosition[]): {
  positions: ReadonlyMap<string, LayoutPosition>;
  nodes: readonly LayoutPosition[];
  width: number;
  height: number;
} {
  if (placed.length === 0) {
    return { positions: new Map(), nodes: [], width: 0, height: 0 };
  }

  let minX = Number.POSITIVE_INFINITY;
  let minY = Number.POSITIVE_INFINITY;
  let maxX = Number.NEGATIVE_INFINITY;
  let maxY = Number.NEGATIVE_INFINITY;
  for (const node of placed) {
    minX = Math.min(minX, node.x);
    minY = Math.min(minY, node.y);
    maxX = Math.max(maxX, node.x + node.width);
    maxY = Math.max(maxY, node.y + node.height);
  }

  const nodes = placed.map((node) => ({
    ...node,
    x: Math.round(node.x - minX),
    y: Math.round(node.y - minY),
  }));
  const positions = new Map<string, LayoutPosition>();
  for (const node of nodes) {
    positions.set(node.id, node);
  }

  return {
    positions,
    nodes,
    width: Math.round(maxX - minX),
    height: Math.round(maxY - minY),
  };
}
