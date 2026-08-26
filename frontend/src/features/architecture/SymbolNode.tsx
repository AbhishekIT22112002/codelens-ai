/* eslint-disable react-refresh/only-export-components -- `symbolNodeSize`, `symbolNodeId` and `symbolTypeIcon` are pure helpers the layout and the inspector must share with this component: the geometry has to agree with what is rendered, and the id format has to agree with the analyzer's. Splitting them into their own module would separate the two halves of one contract. */
/**
 * One symbol on the architecture canvas.
 *
 * Reads at a glance, in this order: **kind** (icon), **name** (mono, the thing you are
 * looking for), **file** (basename only — the full path is in the inspector), and
 * **fan-in / fan-out** chips. Colour is risk; size is fan-in; a left border marks the
 * traversal root.
 *
 * ## Why this file is written the way it is
 *
 * A 500-node canvas renders this component 500 times, and React Flow re-renders a node on
 * every viewport change that touches it. So:
 *
 * - `React.memo` with the default shallow compare. Every field of {@link SymbolNodeData} is
 *   a primitive, so the compare is cheap and correct — which is exactly why the data object
 *   carries flattened primitives instead of the original `GraphNode`.
 * - Class strings are resolved from **module-level** lookup tables. No `cva` call, no
 *   template concatenation, no `cn()` on the hot path beyond one call.
 * - No inline object or array props anywhere: `style={{…}}` or `data={{…}}` in the body
 *   would allocate on every render and defeat the memo of anything below it.
 * - The icon component is looked up once per symbol type in a module-level map, not per
 *   render, and the eleven icons are imported by name rather than through lucide's `icons`
 *   barrel, which would pull the entire set into `vendor` for eleven glyphs.
 *
 * The node's *box* is decided by the layout, not here: {@link symbolNodeSize} is a pure
 * function the canvas calls before laying out, so geometry and rendering agree.
 */

import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import {
  Blocks,
  Box,
  Braces,
  Circle,
  Globe,
  Hash,
  KeyRound,
  ListOrdered,
  Package,
  Parentheses,
  Type,
  Variable,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";

import {
  SYMBOL_TYPES,
  SYMBOL_TYPE_ICONS,
  type RiskLevelValue,
  type SymbolTypeValue,
} from "@/lib/constants";
import { formatCompact } from "@/lib/format";
import { cn } from "@/lib/utils";

/* -------------------------------------------------------------------------- */
/* Geometry                                                                   */
/* -------------------------------------------------------------------------- */

/** Width of a node with no dependents. Every wider size is a multiple of the same grid. */
export const SYMBOL_NODE_WIDTH = 208;

/** Height of a node with no dependents. */
export const SYMBOL_NODE_HEIGHT = 56;

/**
 * Fan-in thresholds and the box each one earns, widest first.
 *
 * Size encodes fan-in — how many things break if this symbol changes — because that is the
 * question the architecture view exists to answer, and area is the one channel a reader
 * takes in without consulting a legend. Steps rather than a continuous scale so that
 * columns still line up and text does not reflow at every value.
 */
const SIZE_STEPS: readonly { minFanIn: number; width: number; height: number }[] = [
  { minFanIn: 25, width: 288, height: 72 },
  { minFanIn: 10, width: 256, height: 66 },
  { minFanIn: 5, width: 232, height: 60 },
  { minFanIn: 2, width: SYMBOL_NODE_WIDTH, height: SYMBOL_NODE_HEIGHT },
  { minFanIn: 0, width: 192, height: 52 },
];

/**
 * The box a symbol with this fan-in gets.
 *
 * Pure and exported so `lib/graph-layout` receives the same numbers the DOM will use — a
 * layout computed against a different size is a layout with overlaps.
 */
export function symbolNodeSize(fanIn: number): { width: number; height: number } {
  const value = Number.isFinite(fanIn) ? Math.max(0, fanIn) : 0;
  for (const step of SIZE_STEPS) {
    if (value >= step.minFanIn) {
      return { width: step.width, height: step.height };
    }
  }
  return { width: SYMBOL_NODE_WIDTH, height: SYMBOL_NODE_HEIGHT };
}

/* -------------------------------------------------------------------------- */
/* Icons                                                                      */
/* -------------------------------------------------------------------------- */

/** The eleven glyphs `SYMBOL_TYPE_ICONS` names, imported individually on purpose. */
const ICON_COMPONENTS: Record<string, LucideIcon> = {
  Blocks,
  Box,
  Braces,
  Globe,
  Hash,
  KeyRound,
  ListOrdered,
  Package,
  Parentheses,
  Type,
  Variable,
};

/** Resolved once per symbol type at module load, not once per node per render. */
const ICON_BY_TYPE = new Map<string, LucideIcon>(
  SYMBOL_TYPES.map((type: SymbolTypeValue) => {
    const name = SYMBOL_TYPE_ICONS[type];
    return [type, ICON_COMPONENTS[name] ?? Circle] as const;
  }),
);

/** The icon for a symbol type. Unknown kinds (the API's `type` is `Loose`) get a dot. */
export function symbolTypeIcon(type: string): LucideIcon {
  return ICON_BY_TYPE.get(type) ?? Circle;
}

/* -------------------------------------------------------------------------- */
/* Tints                                                                      */
/* -------------------------------------------------------------------------- */

/**
 * Risk tint per level: border and a wash, never a solid fill.
 *
 * A canvas of saturated rectangles is unreadable, and the labels have to stay legible in
 * both themes — so risk lives in the border and a 10 % tint, and the text keeps the
 * foreground colour.
 */
const RISK_TINT: Record<RiskLevelValue, string> = {
  low: "border-risk-low/40 bg-risk-low/[0.07]",
  medium: "border-risk-medium/50 bg-risk-medium/[0.08]",
  high: "border-risk-high/60 bg-risk-high/[0.10]",
  critical: "border-risk-critical/70 bg-risk-critical/[0.12]",
};

/** Icon colour per level, so the kind glyph carries the same signal at small sizes. */
const RISK_ICON: Record<RiskLevelValue, string> = {
  low: "text-risk-low",
  medium: "text-risk-medium",
  high: "text-risk-high",
  critical: "text-risk-critical",
};

/* -------------------------------------------------------------------------- */
/* Data contract                                                              */
/* -------------------------------------------------------------------------- */

/**
 * What the canvas puts on a symbol node.
 *
 * Flattened primitives, deliberately: `React.memo`'s shallow compare then does the right
 * thing, and the canvas can rebuild this object per node without invalidating every node.
 * The index signature is what `@xyflow/react`'s `Node<Data>` generic requires.
 */
export interface SymbolNodeData extends Record<string, unknown> {
  /** Short name, already truncated by the canvas. */
  label: string;
  /** Full qualified name, for the native tooltip and the accessible name. */
  qualifiedName: string;
  /** Basename of the file, shown under the label. */
  fileName: string;
  /** Repository-relative path, for the tooltip. */
  filePath: string;
  /** `SymbolType`, or any string the analyzer produced. */
  symbolType: string;
  /** Bucketed `risk`, for colour. */
  riskLevel: RiskLevelValue;
  /** Dependents — how many things break if this changes. Drives the box size. */
  fanIn: number;
  /** Dependencies — what this relies on. */
  fanOut: number;
  /** The traversal root. */
  isRoot: boolean;
  /** Touched by the pull request under review, when the slice came from one. */
  isChanged: boolean;
  /** In the blast radius of a change. */
  isImpacted: boolean;
  /** Part of the highlighted set (a cycle, a search hit). */
  isHighlighted: boolean;
  /** Outside focus mode's reachable set, or not matching the search. */
  isDimmed: boolean;
  /** A test symbol; drawn with a lighter weight so tests do not shout. */
  isTest: boolean;
}

/** The React Flow node type this component renders. */
export type SymbolFlowNode = Node<SymbolNodeData, "symbol">;

/** The `nodeTypes` key. Must match {@link SymbolFlowNode}'s type parameter. */
export const SYMBOL_NODE_TYPE = "symbol";

/**
 * Separator in the analyzer's canonical node ids.
 *
 * Mirrors `NODE_ID_SEPARATOR` in `app/repositories/symbol.py`, which in turn mirrors
 * `codelens_analyzer.models.NODE_ID_SEPARATOR`. Three copies of one constant, because the
 * three layers do not share a schema — so it is worth saying where the other two are.
 */
export const NODE_ID_SEPARATOR = "::";

/**
 * The canonical graph node id for a symbol: `"{file_path}::{qualified_name}"`.
 *
 * Needed because `SymbolRead` (from `/symbols/{id}`) identifies a symbol by UUID while the
 * graph speaks node ids, so following a caller from the inspector back to the canvas means
 * rebuilding the id the same way the server does.
 */
export function symbolNodeId(
  filePath: string | null | undefined,
  qualifiedName: string,
): string {
  return `${filePath ?? ""}${NODE_ID_SEPARATOR}${qualifiedName}`;
}

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Handles are invisible: this graph is read, not wired. */
const HANDLE_CLASS = "!size-1 !min-w-0 !min-h-0 !border-0 !bg-transparent";

/**
 * A compact symbol card.
 *
 * Fills the box the layout assigned (`h-full w-full`), so changing
 * {@link symbolNodeSize} needs no change here.
 */
export const SymbolNode = React.memo(function SymbolNode({
  data,
  selected,
}: NodeProps<SymbolFlowNode>): React.JSX.Element {
  const Icon = symbolTypeIcon(data.symbolType);
  const tooltip = `${data.qualifiedName}\n${data.filePath}\n${String(data.fanIn)} dependents · ${String(data.fanOut)} dependencies`;

  return (
    <div
      title={tooltip}
      className={cn(
        "flex h-full w-full flex-col justify-center gap-0.5 overflow-hidden rounded-md border px-2.5 py-1.5",
        "transition-opacity",
        RISK_TINT[data.riskLevel],
        data.isChanged && "border-primary bg-primary/[0.12]",
        data.isRoot && "border-l-[3px] border-l-primary",
        data.isHighlighted && "ring-2 ring-ring ring-offset-1 ring-offset-background",
        selected === true && "ring-2 ring-primary ring-offset-1 ring-offset-background",
        data.isDimmed && "opacity-25",
      )}
    >
      <Handle
        type="target"
        position={Position.Left}
        isConnectable={false}
        className={HANDLE_CLASS}
      />

      <div className="flex min-w-0 items-center gap-1.5">
        <Icon
          aria-hidden="true"
          className={cn("size-3.5 shrink-0", RISK_ICON[data.riskLevel])}
        />
        <span
          className={cn(
            "min-w-0 flex-1 truncate font-mono text-[11.5px] leading-tight text-foreground",
            data.isTest ? "font-normal" : "font-medium",
          )}
        >
          {data.label}
        </span>
        {data.isImpacted && !data.isChanged ? (
          <span
            aria-hidden="true"
            className="size-1.5 shrink-0 rounded-full bg-risk-high"
            title="In the blast radius"
          />
        ) : null}
      </div>

      <div className="flex min-w-0 items-center gap-1.5 text-[10px] leading-tight text-muted-foreground">
        <span className="min-w-0 flex-1 truncate">{data.fileName}</span>
        <span className="shrink-0 tabular-nums" title="Dependents (fan-in)">
          {`←${formatCompact(data.fanIn)}`}
        </span>
        <span className="shrink-0 tabular-nums" title="Dependencies (fan-out)">
          {`→${formatCompact(data.fanOut)}`}
        </span>
      </div>

      <Handle
        type="source"
        position={Position.Right}
        isConnectable={false}
        className={HANDLE_CLASS}
      />
    </div>
  );
});

export default SymbolNode;
