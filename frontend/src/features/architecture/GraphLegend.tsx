/**
 * What the canvas's colours, sizes and line styles mean.
 *
 * A legend earns its space only if it explains an encoding a reader cannot guess. Four
 * things here qualify: the risk ramp (which colour is worse), node size (why some cards are
 * bigger), the eight line styles (which arrow is a call and which is an import), and the
 * three markers. Everything else the canvas draws is self-evident and is left out.
 *
 * It reads `relationshipTypes` from the store so a type the reader has switched off is shown
 * struck through rather than silently missing — a legend that lists a line style the canvas
 * is not drawing is worse than no legend.
 *
 * Collapsible, and closed on a narrow viewport: this is reference material, not a control.
 */

import { ChevronDown, Info } from "lucide-react";
import * as React from "react";

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import {
  RELATIONSHIP_COLORS,
  RELATIONSHIP_TYPES,
  RISK_COLORS,
  RISK_SCORE_BOUNDS,
  type RelationshipTypeValue,
  type RiskLevelValue,
} from "@/lib/constants";
import { cn } from "@/lib/utils";
import { useGraphStore } from "@/stores/graphStore";

/* -------------------------------------------------------------------------- */
/* Rows                                                                       */
/* -------------------------------------------------------------------------- */

/** Lower bound of each risk band, so the ramp can be labelled `0–30`, `31–60`, … */
const RISK_BAND_START: Record<RiskLevelValue, number> = {
  low: 0,
  medium: RISK_SCORE_BOUNDS.low + 1,
  high: RISK_SCORE_BOUNDS.medium + 1,
  critical: RISK_SCORE_BOUNDS.high + 1,
};

/**
 * Stroke width and dash per relationship type — the same table `GraphCanvas` draws with.
 *
 * Duplicated rather than exported from the canvas so the legend does not import a module
 * that pulls in React Flow: the legend renders on the first paint of the page, the canvas
 * chunk may still be arriving.
 */
const LINE_STYLE: Record<RelationshipTypeValue, { width: number; dash?: string }> = {
  calls: { width: 1.5 },
  imports: { width: 1.25, dash: "6 4" },
  extends: { width: 2.5 },
  implements: { width: 2, dash: "6 4" },
  defines: { width: 1, dash: "1 4" },
  exposes: { width: 1.75 },
  uses: { width: 1.25, dash: "4 3" },
  tests: { width: 1.25, dash: "2 3" },
};

/** The three node sizes worth naming, out of the five `symbolNodeSize` produces. */
const SIZE_ROWS: readonly { width: number; label: string }[] = [
  { width: 16, label: "0–1 dependents" },
  { width: 26, label: "5–9" },
  { width: 36, label: "25+" },
];

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Props for {@link GraphLegend}. */
export interface GraphLegendProps {
  /** Start expanded. Default `true` on `sm` and up; the page decides. */
  defaultOpen?: boolean;
  className?: string;
}

export function GraphLegend({
  defaultOpen = true,
  className,
}: GraphLegendProps): React.JSX.Element {
  const [open, setOpen] = React.useState(defaultOpen);
  const relationshipTypes = useGraphStore((state) => state.relationshipTypes);
  const enabled = React.useMemo(() => new Set<string>(relationshipTypes), [relationshipTypes]);

  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      className={cn(
        "w-56 rounded-lg border border-border bg-card/95 shadow-panel backdrop-blur",
        className,
      )}
    >
      <CollapsibleTrigger
        className={cn(
          "flex w-full items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-[11px] font-medium text-muted-foreground",
          "transition-colors hover:text-foreground",
          "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
        )}
      >
        <Info className="size-3.5" aria-hidden="true" />
        <span className="flex-1 text-left">Legend</span>
        <ChevronDown
          aria-hidden="true"
          className={cn("size-3.5 transition-transform", open && "rotate-180")}
        />
      </CollapsibleTrigger>

      <CollapsibleContent animated={false}>
        <div className="space-y-2.5 border-t border-border px-2.5 py-2">
          {/* Risk ramp ------------------------------------------------- */}
          <section aria-labelledby="legend-risk">
            <h3
              id="legend-risk"
              className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground"
            >
              Node colour · risk
            </h3>
            <ul className="space-y-0.5">
              {(Object.keys(RISK_COLORS) as RiskLevelValue[]).map((level) => (
                <li key={level} className="flex items-center gap-2 text-[11px]">
                  <span
                    aria-hidden="true"
                    className={cn(
                      "size-3 shrink-0 rounded-sm border",
                      RISK_COLORS[level].border,
                      RISK_COLORS[level].bgSoft,
                    )}
                  />
                  <span className={cn("flex-1", RISK_COLORS[level].text)}>
                    {RISK_COLORS[level].label}
                  </span>
                  <span className="tabular-nums text-muted-foreground">
                    {`${String(RISK_BAND_START[level])}–${String(RISK_SCORE_BOUNDS[level])}`}
                  </span>
                </li>
              ))}
            </ul>
          </section>

          {/* Size ------------------------------------------------------ */}
          <section aria-labelledby="legend-size">
            <h3
              id="legend-size"
              className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground"
            >
              Node size · fan-in
            </h3>
            <ul className="space-y-0.5">
              {SIZE_ROWS.map((row) => (
                <li key={row.label} className="flex items-center gap-2 text-[11px]">
                  <span className="flex w-10 shrink-0 justify-start">
                    <span
                      aria-hidden="true"
                      className="h-2.5 rounded-sm border border-border bg-muted"
                      style={{ width: `${String(row.width)}px` }}
                    />
                  </span>
                  <span className="flex-1 text-muted-foreground">{row.label}</span>
                </li>
              ))}
            </ul>
          </section>

          {/* Edges ----------------------------------------------------- */}
          <section aria-labelledby="legend-edges">
            <h3
              id="legend-edges"
              className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground"
            >
              Edges · relationship
            </h3>
            <ul className="space-y-0.5">
              {RELATIONSHIP_TYPES.map((type) => {
                const style = LINE_STYLE[type];
                const isEnabled = enabled.has(type);
                return (
                  <li
                    key={type}
                    className={cn(
                      "flex items-center gap-2 text-[11px]",
                      !isEnabled && "opacity-45",
                    )}
                  >
                    <svg
                      aria-hidden="true"
                      viewBox="0 0 40 8"
                      className="h-2 w-10 shrink-0 overflow-visible"
                    >
                      <line
                        x1="0"
                        y1="4"
                        x2="40"
                        y2="4"
                        stroke={RELATIONSHIP_COLORS[type].stroke}
                        strokeWidth={style.width}
                        strokeDasharray={style.dash}
                        strokeLinecap="round"
                      />
                    </svg>
                    <span
                      className={cn(
                        "flex-1 text-muted-foreground",
                        !isEnabled && "line-through",
                      )}
                    >
                      {RELATIONSHIP_COLORS[type].label}
                    </span>
                    {isEnabled ? null : (
                      <span className="text-[10px] text-muted-foreground">hidden</span>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>

          {/* Markers --------------------------------------------------- */}
          <section aria-labelledby="legend-markers">
            <h3
              id="legend-markers"
              className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground"
            >
              Markers
            </h3>
            <ul className="space-y-0.5 text-[11px] text-muted-foreground">
              <li className="flex items-center gap-2">
                <span
                  aria-hidden="true"
                  className="size-3 shrink-0 rounded-sm border border-l-[3px] border-border border-l-primary bg-muted"
                />
                <span className="flex-1">Traversal root</span>
              </li>
              <li className="flex items-center gap-2">
                <span
                  aria-hidden="true"
                  className="size-3 shrink-0 rounded-sm border border-primary bg-primary/15"
                />
                {/* `is_changed` marks the symbols the walk started from — the changed set in
                    a pull-request view, the matched root here. */}
                <span className="flex-1">Walk seed</span>
              </li>
              <li className="flex items-center gap-2">
                <span className="flex w-3 shrink-0 justify-center">
                  <span aria-hidden="true" className="size-1.5 rounded-full bg-risk-high" />
                </span>
                <span className="flex-1">In the blast radius</span>
              </li>
              <li className="flex items-center gap-2">
                <span
                  aria-hidden="true"
                  className="size-3 shrink-0 rounded-sm bg-muted ring-2 ring-ring"
                />
                <span className="flex-1">Highlighted cycle or hit</span>
              </li>
            </ul>
          </section>
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}
GraphLegend.displayName = "GraphLegend";

export default GraphLegend;
