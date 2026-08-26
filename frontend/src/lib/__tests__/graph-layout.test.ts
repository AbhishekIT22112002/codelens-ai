/**
 * `lib/graph-layout` — `layeredLayout` on the two graphs that break naive layouts.
 *
 * No dagre, no elk: the layout is hand-written, which means the properties a layout library
 * would guarantee have to be asserted here instead. Two inputs cover the interesting failure
 * modes:
 *
 * - a **diamond** (`a → b`, `a → c`, `b → d`, `c → d`). A depth assigned by a plain BFS puts
 *   `d` one hop below `b`; longest-path layering must put it two hops below `a`, or the `c → d`
 *   edge points sideways. `b` and `c` must share a layer without sharing a coordinate.
 * - a **disconnected** graph (two two-node components plus an isolated node). A layout that
 *   only walks from "the" root leaves the other components stacked on top of the first at the
 *   origin — the classic symptom being a pile of nodes in one corner.
 *
 * Plus determinism: same input, same output, every time. A layout that shuffled between renders
 * would make the graph canvas jump on every refetch.
 *
 * ## Why the module is imported as a namespace
 *
 * `lib/graph-layout.ts` is owned by the architecture-graph surface, and the contract fixed here
 * is only the part this test depends on — `(nodes, edges)` in, a position per node out. Pinning
 * the parameter types locally keeps a wider or more optional signature there from breaking this
 * file, and the position reader below accepts any of the shapes a layout is reasonably written
 * to return (a flat `{x, y}`, React Flow's nested `{position: {x, y}}`, an array or a `Map`).
 */

import { describe, expect, it } from "vitest";

import * as graphLayout from "@/lib/graph-layout";

/* -------------------------------------------------------------------------- */
/* The contract this test depends on                                          */
/* -------------------------------------------------------------------------- */

/** The measured box the layout is asked to place. */
interface LayoutNodeInput {
  id: string;
  width: number;
  height: number;
}

/** A directed edge between two {@link LayoutNodeInput} ids. */
interface LayoutEdgeInput {
  id: string;
  source: string;
  target: string;
}

/** A resolved position, in whichever shape the layout module returns it. */
interface Placed {
  x: number;
  y: number;
}

// A cast, not a re-declaration: the real signature lives in the module under test and may
// accept more than this test supplies. `unknown` on the way out forces the reader below to
// narrow rather than trust a shape.
const layeredLayout = graphLayout.layeredLayout as unknown as (
  nodes: readonly LayoutNodeInput[],
  edges: readonly LayoutEdgeInput[],
) => unknown;

/* -------------------------------------------------------------------------- */
/* Reading whatever came back                                                 */
/* -------------------------------------------------------------------------- */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

/** Pull `{x, y}` off a placed node, flat or nested under `position`. */
function readPoint(value: unknown): Placed | null {
  if (!isRecord(value)) {
    return null;
  }
  const direct = { x: value.x, y: value.y };
  if (typeof direct.x === "number" && typeof direct.y === "number") {
    return { x: direct.x, y: direct.y };
  }
  const nested = value.position;
  if (isRecord(nested) && typeof nested.x === "number" && typeof nested.y === "number") {
    return { x: nested.x, y: nested.y };
  }
  return null;
}

/**
 * Normalise a layout result into `id → {x, y}`.
 *
 * Accepts an array of placed nodes, a `Map`, a `{ nodes: [...] }` envelope, or a plain
 * id-keyed object — so this test asserts on the layout's *behaviour* rather than on the
 * container the sibling module happens to have chosen.
 */
function positions(result: unknown): Map<string, Placed> {
  const placed = new Map<string, Placed>();

  const fromEntry = (id: unknown, value: unknown): void => {
    const point = readPoint(value);
    if (typeof id === "string" && point !== null) {
      placed.set(id, point);
    }
  };

  if (result instanceof Map) {
    for (const [id, value] of result as Map<unknown, unknown>) {
      fromEntry(id, value);
    }
    return placed;
  }

  const list = Array.isArray(result)
    ? result
    : isRecord(result) && Array.isArray(result.nodes)
      ? result.nodes
      : null;

  if (list !== null) {
    for (const entry of list) {
      if (isRecord(entry)) {
        fromEntry(entry.id, entry);
      }
    }
    return placed;
  }

  if (isRecord(result)) {
    for (const [id, value] of Object.entries(result)) {
      fromEntry(id, value);
    }
  }
  return placed;
}

/** Every coordinate is a real, finite number — no `NaN` from an empty-layer division. */
function expectFinite(placed: Map<string, Placed>): void {
  for (const [id, point] of placed) {
    expect(Number.isFinite(point.x), `${id}.x is finite`).toBe(true);
    expect(Number.isFinite(point.y), `${id}.y is finite`).toBe(true);
  }
}

/** No two nodes were placed at the same point. */
function expectNoOverlap(placed: Map<string, Placed>): void {
  const seen = new Map<string, string>();
  for (const [id, point] of placed) {
    const key = `${String(point.x)},${String(point.y)}`;
    const existing = seen.get(key);
    expect(existing, `${id} overlaps ${existing ?? ""} at ${key}`).toBeUndefined();
    seen.set(key, id);
  }
}

/** Require a node the layout was asked to place. */
function at(placed: Map<string, Placed>, id: string): Placed {
  const point = placed.get(id);
  expect(point, `layout returned a position for "${id}"`).toBeDefined();
  // Narrowing for the compiler; the assertion above is what fails the test.
  return point ?? { x: Number.NaN, y: Number.NaN };
}

/**
 * The axis the layers were laid out along.
 *
 * A Sugiyama layout can run top-to-bottom or left-to-right, and which one this module chose is
 * its business. What matters is that *some* axis exists on which every edge points forward —
 * that is what "layered" means. Returns `null` when neither axis satisfies it, which is the
 * interesting failure.
 */
function layerAxis(
  placed: Map<string, Placed>,
  edges: readonly LayoutEdgeInput[],
): "x" | "y" | null {
  for (const axis of ["y", "x"] as const) {
    const forward = edges.every((edge) => {
      const source = placed.get(edge.source);
      const target = placed.get(edge.target);
      return source !== undefined && target !== undefined && source[axis] < target[axis];
    });
    if (forward) {
      return axis;
    }
  }
  return null;
}

/** The other axis — the one nodes are spread along *within* a layer. */
function crossAxis(axis: "x" | "y"): "x" | "y" {
  return axis === "x" ? "y" : "x";
}

/* -------------------------------------------------------------------------- */
/* Fixtures                                                                   */
/* -------------------------------------------------------------------------- */

const NODE_WIDTH = 180;
const NODE_HEIGHT = 48;

function box(id: string): LayoutNodeInput {
  return { id, width: NODE_WIDTH, height: NODE_HEIGHT };
}

function edge(source: string, target: string): LayoutEdgeInput {
  return { id: `${source}->${target}`, source, target };
}

/**
 * ```
 *      a
 *     / \
 *    b   c
 *     \ /
 *      d
 * ```
 */
const DIAMOND_NODES: readonly LayoutNodeInput[] = [box("a"), box("b"), box("c"), box("d")];
const DIAMOND_EDGES: readonly LayoutEdgeInput[] = [
  edge("a", "b"),
  edge("a", "c"),
  edge("b", "d"),
  edge("c", "d"),
];

/**
 * ```
 *   a → b      c → d      e
 * ```
 * Two independent components and one isolated node.
 */
const SPLIT_NODES: readonly LayoutNodeInput[] = [
  box("a"),
  box("b"),
  box("c"),
  box("d"),
  box("e"),
];
const SPLIT_EDGES: readonly LayoutEdgeInput[] = [edge("a", "b"), edge("c", "d")];

/* -------------------------------------------------------------------------- */
/* Diamond                                                                    */
/* -------------------------------------------------------------------------- */

describe("layeredLayout — a diamond", () => {
  it("places every node exactly once, at finite coordinates", () => {
    const placed = positions(layeredLayout(DIAMOND_NODES, DIAMOND_EDGES));

    expect([...placed.keys()].sort()).toEqual(["a", "b", "c", "d"]);
    expectFinite(placed);
  });

  it("never puts two nodes at the same point", () => {
    expectNoOverlap(positions(layeredLayout(DIAMOND_NODES, DIAMOND_EDGES)));
  });

  it("orders every edge forward along one axis", () => {
    const placed = positions(layeredLayout(DIAMOND_NODES, DIAMOND_EDGES));
    expect(layerAxis(placed, DIAMOND_EDGES)).not.toBeNull();
  });

  it("gives the sink its longest-path depth, not its shortest", () => {
    const placed = positions(layeredLayout(DIAMOND_NODES, DIAMOND_EDGES));
    const axis = layerAxis(placed, DIAMOND_EDGES);
    expect(axis).not.toBeNull();
    if (axis === null) {
      return;
    }

    const a = at(placed, "a");
    const b = at(placed, "b");
    const c = at(placed, "c");
    const d = at(placed, "d");

    // `b` and `c` are the same distance from the root, so they share a layer…
    expect(b[axis]).toBe(c[axis]);
    // …and are separated across it, rather than stacked.
    expect(b[crossAxis(axis)]).not.toBe(c[crossAxis(axis)]);

    // `d` sits a full layer past both, so `b → d` and `c → d` are the same length. A BFS depth
    // would have put it level with the deeper of the two.
    const layerGap = b[axis] - a[axis];
    expect(layerGap).toBeGreaterThan(0);
    expect(d[axis] - b[axis]).toBeCloseTo(layerGap, 6);
    expect(d[axis] - a[axis]).toBeCloseTo(layerGap * 2, 6);
  });

  it("is deterministic across runs and across identical inputs", () => {
    const first = layeredLayout(DIAMOND_NODES, DIAMOND_EDGES);
    const second = layeredLayout(DIAMOND_NODES, DIAMOND_EDGES);
    // A separately built but identical graph, so nothing can be memoised by reference.
    const third = layeredLayout(
      [box("a"), box("b"), box("c"), box("d")],
      [edge("a", "b"), edge("a", "c"), edge("b", "d"), edge("c", "d")],
    );

    const asObject = (result: unknown): Record<string, Placed> =>
      Object.fromEntries([...positions(result).entries()].sort(([left], [right]) =>
        left.localeCompare(right),
      ));

    expect(asObject(second)).toEqual(asObject(first));
    expect(asObject(third)).toEqual(asObject(first));
  });
});

/* -------------------------------------------------------------------------- */
/* Disconnected                                                               */
/* -------------------------------------------------------------------------- */

describe("layeredLayout — a disconnected graph", () => {
  it("places every node, including the isolated one", () => {
    const placed = positions(layeredLayout(SPLIT_NODES, SPLIT_EDGES));

    expect([...placed.keys()].sort()).toEqual(["a", "b", "c", "d", "e"]);
    expectFinite(placed);
  });

  it("never puts two nodes at the same point", () => {
    // The failure this catches: every component laid out from its own origin, so `a` and `c`
    // both land at (0, 0) and the canvas shows three nodes where there are five.
    expectNoOverlap(positions(layeredLayout(SPLIT_NODES, SPLIT_EDGES)));
  });

  it("packs the two components side by side rather than on top of each other", () => {
    const placed = positions(layeredLayout(SPLIT_NODES, SPLIT_EDGES));
    const axis = layerAxis(placed, SPLIT_EDGES);
    expect(axis).not.toBeNull();
    if (axis === null) {
      return;
    }

    // Both components are two layers deep, so they necessarily share the layer axis; the
    // separation has to happen across it.
    const cross = crossAxis(axis);
    const left = [at(placed, "a")[cross], at(placed, "b")[cross]];
    const right = [at(placed, "c")[cross], at(placed, "d")[cross]];

    const leftMax = Math.max(...left);
    const leftMin = Math.min(...left);
    const rightMax = Math.max(...right);
    const rightMin = Math.min(...right);

    const disjoint = leftMax < rightMin || rightMax < leftMin;
    expect(disjoint, "the two components occupy disjoint bands across the layer axis").toBe(true);
  });

  it("is deterministic for a disconnected graph too", () => {
    const first = positions(layeredLayout(SPLIT_NODES, SPLIT_EDGES));
    const second = positions(layeredLayout(SPLIT_NODES, SPLIT_EDGES));

    expect([...second.entries()].sort()).toEqual([...first.entries()].sort());
  });
});

/* -------------------------------------------------------------------------- */
/* Degenerate inputs                                                          */
/* -------------------------------------------------------------------------- */

describe("layeredLayout — degenerate inputs", () => {
  it("returns nothing for an empty graph instead of throwing", () => {
    expect(positions(layeredLayout([], [])).size).toBe(0);
  });

  it("places a single node", () => {
    const placed = positions(layeredLayout([box("only")], []));

    expect(placed.size).toBe(1);
    expectFinite(placed);
  });

  it("ignores an edge whose endpoints are not in the node list", () => {
    // The API can truncate a graph slice mid-traversal, so a dangling edge is a real input.
    const placed = positions(
      layeredLayout([box("a"), box("b")], [edge("a", "b"), edge("b", "ghost")]),
    );

    expect([...placed.keys()].sort()).toEqual(["a", "b"]);
    expectFinite(placed);
    expectNoOverlap(placed);
  });

  it("survives a self-loop and a two-node cycle without hanging", () => {
    // Cycles are normal in real dependency graphs — `CycleWarnings` exists because of them.
    const cyclic = positions(
      layeredLayout(
        [box("a"), box("b")],
        [edge("a", "a"), edge("a", "b"), edge("b", "a")],
      ),
    );

    expect([...cyclic.keys()].sort()).toEqual(["a", "b"]);
    expectFinite(cyclic);
    expectNoOverlap(cyclic);
  });
});
