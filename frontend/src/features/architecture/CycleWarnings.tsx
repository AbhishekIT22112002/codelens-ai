/* eslint-disable react-refresh/only-export-components -- `cycleKey` is the highlight identity this list writes into `graphStore`, so anything else that wants to highlight the same ring has to build the key the same way. */
/**
 * Dependency cycles found in the slice on screen, click to highlight.
 *
 * A cycle is the one structural fact in this view that is always worth acting on: it blocks
 * incremental builds, it makes modules impossible to test in isolation, and it is the usual
 * reason a "small" change has a blast radius nobody predicted. So it gets a list of its own
 * rather than being left for the reader to spot in the drawing.
 *
 * The rings come from `GraphResponse.cycles` — the API detects them during the traversal
 * (`app/api/v1/graph.py::_detect_cycles`) — and each entry is a list of node ids where the
 * last member points back at the first. Clicking a row writes the ring into
 * `graphStore.highlightedNodeIds`, which is what makes the canvas dim everything else;
 * clicking the live row again clears it. Expanding a row lists the members, each of which
 * selects that node.
 *
 * Two-member rings are called out separately: a mutual import between two modules is common
 * and often deliberate, while a ring of three or more is nearly always an accident.
 */

import { ArrowRight, ChevronDown, CircleCheck, RotateCcw } from "lucide-react";
import * as React from "react";

import { ErrorState } from "@/components/common/ErrorState";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { formatNumber, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useGraphStore } from "@/stores/graphStore";
import type { GraphNode } from "@/types";

/* -------------------------------------------------------------------------- */
/* Helpers                                                                    */
/* -------------------------------------------------------------------------- */

/** Rows shown before the "show all" affordance appears. */
const INITIAL_ROWS = 6;

/** Members named inline on a collapsed row. */
const INLINE_MEMBERS = 3;

/** Longest label drawn inline. */
const MAX_LABEL = 22;

/**
 * A stable key for one ring, used as the highlight source so the live row can be marked.
 *
 * The ids themselves, in order — two rings over the same nodes in a different order are
 * genuinely different cycles.
 */
export function cycleKey(cycle: readonly string[]): string {
  return `cycle:${cycle.join("→")}`;
}

/** The display name for a node id: its label if the node is on screen, else the id's tail. */
function labelFor(nodeId: string, nodes: ReadonlyMap<string, GraphNode>): string {
  const node = nodes.get(nodeId);
  if (node !== undefined) {
    return node.label === "" ? node.qualified_name : node.label;
  }
  // Node ids are `path::Qualified.name`; the tail is the readable half.
  const separator = nodeId.lastIndexOf("::");
  return separator === -1 ? nodeId : nodeId.slice(separator + 2);
}

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Props for {@link CycleWarnings}. */
export interface CycleWarningsProps {
  /** `GraphResponse.cycles` — rings of node ids. */
  cycles?: readonly string[][];
  /** Nodes of the current slice, for turning ids into labels. */
  nodesById: ReadonlyMap<string, GraphNode>;
  /** Called with the ring to emphasise, or `null` to clear. */
  onHighlight: (cycle: readonly string[] | null, key: string | null) => void;
  /** Select one member — the inspector then shows it. */
  onSelectNode?: (nodeId: string) => void;
  /** First load of the graph. */
  isLoading?: boolean;
  /** The graph request failed. */
  error?: unknown;
  onRetry?: () => void;
  className?: string;
}

export function CycleWarnings({
  cycles,
  nodesById,
  onHighlight,
  onSelectNode,
  isLoading = false,
  error,
  onRetry,
  className,
}: CycleWarningsProps): React.JSX.Element {
  const [expanded, setExpanded] = React.useState(false);
  const highlightSource = useGraphStore((state) => state.highlightSource);

  const rings = React.useMemo(() => {
    const source = cycles ?? [];
    // Longest first: a ring of six is a bigger problem than a mutual import.
    return [...source]
      .filter((cycle) => cycle.length > 0)
      .sort((a, b) => b.length - a.length)
      .map((cycle) => ({ cycle, key: cycleKey(cycle) }));
  }, [cycles]);

  const visible = expanded ? rings : rings.slice(0, INITIAL_ROWS);

  const toggle = React.useCallback(
    (cycle: readonly string[], key: string) => {
      if (highlightSource === key) {
        onHighlight(null, null);
      } else {
        onHighlight(cycle, key);
      }
    },
    [highlightSource, onHighlight],
  );

  /* ---- States --------------------------------------------------------- */

  let body: React.ReactNode;

  if (error !== undefined && error !== null) {
    body = (
      <ErrorState
        size="sm"
        bordered={false}
        error={error}
        title="Cycles could not be loaded"
        description="The graph request failed, so this list is unknown rather than empty."
        onRetry={onRetry}
      />
    );
  } else if (isLoading) {
    body = (
      <div className="space-y-2" aria-busy="true">
        <span className="sr-only">Looking for dependency cycles</span>
        {[0, 1, 2].map((row) => (
          <Skeleton key={row} className="h-9 rounded-md" />
        ))}
      </div>
    );
  } else if (rings.length === 0) {
    body = (
      <p className="flex items-start gap-2 text-xs leading-relaxed text-muted-foreground">
        <CircleCheck className="mt-0.5 size-3.5 shrink-0 text-risk-low" aria-hidden="true" />
        <span>
          No cycles in this slice. That is a property of what is drawn, not of the whole
          repository — a deeper walk can still find one.
        </span>
      </p>
    );
  } else {
    body = (
      <div className="space-y-1.5">
        <ul className="space-y-1.5">
          {visible.map(({ cycle, key }) => (
            <CycleRow
              key={key}
              cycle={cycle}
              cycleId={key}
              nodesById={nodesById}
              isActive={highlightSource === key}
              onToggle={toggle}
              onSelectNode={onSelectNode}
            />
          ))}
        </ul>

        {rings.length > INITIAL_ROWS ? (
          <Button
            variant="ghost"
            size="sm"
            className="w-full"
            onClick={() => {
              setExpanded((current) => !current);
            }}
          >
            {expanded
              ? "Show fewer"
              : `Show all ${formatNumber(rings.length)} cycles`}
          </Button>
        ) : null}
      </div>
    );
  }

  return (
    <Card className={cn("overflow-hidden", className)}>
      <CardHeader className="gap-1 pb-3">
        <div className="flex items-center justify-between gap-2">
          <CardTitle className="flex items-center gap-2 text-sm">
            <RotateCcw className="size-4 text-muted-foreground" aria-hidden="true" />
            Dependency cycles
          </CardTitle>
          {rings.length === 0 ? null : (
            <Badge variant={rings.some((ring) => ring.cycle.length > 2) ? "warning" : "outline"}>
              {formatNumber(rings.length)}
            </Badge>
          )}
        </div>
        <CardDescription className="text-xs">
          Rings where every member depends, transitively, on itself.
        </CardDescription>
      </CardHeader>
      <CardContent>{body}</CardContent>
    </Card>
  );
}
CycleWarnings.displayName = "CycleWarnings";

/* -------------------------------------------------------------------------- */
/* One ring                                                                   */
/* -------------------------------------------------------------------------- */

interface CycleRowProps {
  cycle: readonly string[];
  cycleId: string;
  nodesById: ReadonlyMap<string, GraphNode>;
  isActive: boolean;
  onToggle: (cycle: readonly string[], key: string) => void;
  onSelectNode?: (nodeId: string) => void;
}

function CycleRow({
  cycle,
  cycleId,
  nodesById,
  isActive,
  onToggle,
  onSelectNode,
}: CycleRowProps): React.JSX.Element {
  const [open, setOpen] = React.useState(false);
  const inline = cycle.slice(0, INLINE_MEMBERS);
  const hidden = cycle.length - inline.length;

  return (
    <li
      className={cn(
        "rounded-md border transition-colors",
        isActive ? "border-ring bg-accent/50" : "border-border bg-card",
      )}
    >
      <div className="flex items-stretch">
        <button
          type="button"
          aria-pressed={isActive}
          onClick={() => {
            onToggle(cycle, cycleId);
          }}
          className={cn(
            "min-w-0 flex-1 rounded-l-md px-2.5 py-2 text-left",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset",
          )}
        >
          <span className="flex min-w-0 flex-wrap items-center gap-x-1 gap-y-0.5">
            {inline.map((nodeId, index) => (
              <React.Fragment key={`${cycleId}-${nodeId}-${String(index)}`}>
                {index === 0 ? null : (
                  <ArrowRight
                    className="size-3 shrink-0 text-muted-foreground"
                    aria-hidden="true"
                  />
                )}
                <span className="truncate font-mono text-[11px] text-foreground">
                  {truncateMiddle(labelFor(nodeId, nodesById), MAX_LABEL)}
                </span>
              </React.Fragment>
            ))}
            {hidden > 0 ? (
              <span className="text-[11px] text-muted-foreground">
                {`+${formatNumber(hidden)} more`}
              </span>
            ) : null}
            <ArrowRight className="size-3 shrink-0 text-muted-foreground" aria-hidden="true" />
            <span className="text-[11px] text-muted-foreground">back to start</span>
          </span>
          <span className="mt-0.5 block text-[10px] text-muted-foreground">
            {cycle.length === 2
              ? "Mutual dependency between two symbols"
              : `${formatNumber(cycle.length)} symbols in the ring`}
            {isActive ? " · highlighted" : ""}
          </span>
        </button>

        <button
          type="button"
          aria-expanded={open}
          aria-controls={`${cycleId}-members`}
          aria-label={open ? "Hide the members of this cycle" : "Show the members of this cycle"}
          onClick={() => {
            setOpen((current) => !current);
          }}
          className={cn(
            "flex w-8 shrink-0 items-center justify-center rounded-r-md text-muted-foreground transition-colors",
            "hover:bg-accent hover:text-accent-foreground",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset",
          )}
        >
          <ChevronDown
            aria-hidden="true"
            className={cn("size-4 transition-transform", open && "rotate-180")}
          />
        </button>
      </div>

      {open ? (
        <ol id={`${cycleId}-members`} className="border-t border-border px-2.5 py-1.5">
          {cycle.map((nodeId, index) => {
            const node = nodesById.get(nodeId);
            return (
              <li key={`${cycleId}-member-${String(index)}`}>
                <button
                  type="button"
                  disabled={onSelectNode === undefined}
                  onClick={() => {
                    onSelectNode?.(nodeId);
                  }}
                  className={cn(
                    "w-full rounded px-1 py-1 text-left transition-colors",
                    "hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                    "disabled:pointer-events-none",
                  )}
                >
                  <span className="block truncate font-mono text-[11px] text-foreground">
                    {labelFor(nodeId, nodesById)}
                  </span>
                  <span className="block truncate text-[10px] text-muted-foreground">
                    {node === undefined
                      ? "not in the current slice"
                      : truncateMiddle(node.file_path, 44)}
                  </span>
                </button>
              </li>
            );
          })}
        </ol>
      ) : null}
    </li>
  );
}

export default CycleWarnings;
