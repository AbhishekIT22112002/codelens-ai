/**
 * The graph toolbar: everything that changes what the canvas is asked for or how it draws.
 *
 * A full-width strip above the canvas rather than a floating panel. Floating panels are for
 * things you glance at (the legend); this is a control surface with eleven interactive
 * elements, and a 15rem overlay would either truncate the labels or cover the graph.
 *
 * ## Depth and direction are disabled without a root — on purpose
 *
 * `GET /repositories/{id}/graph` ignores both parameters when `root` is absent: with no
 * root it returns the most connected slice of the whole repository, ranked by fan-in plus
 * fan-out (`app/api/v1/graph.py::_graph_slice`). Leaving a live-looking slider that changes
 * nothing is the kind of small dishonesty that makes a tool feel broken, so the two
 * controls are disabled with a tooltip that says how to get a root: double-click a node.
 *
 * ## The node-count guard
 *
 * `truncated: true` is a successful answer to a query that was too broad. The banner states
 * exactly how many nodes were left out — `stats.total_nodes - stats.node_count`, both of
 * which the API sends for this purpose — and names the three ways to narrow the view.
 * Silently drawing 500 of 48,000 nodes as if they were the graph would misrepresent the one
 * number this product must not get wrong.
 */

import {
  AlertTriangle,
  Crosshair,
  Download,
  FileJson,
  Expand,
  Image as ImageIcon,
  Maximize2,
  RefreshCw,
  Shrink,
  Undo2,
} from "lucide-react";
import * as React from "react";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import { SimpleTooltip } from "@/components/ui/tooltip";
import {
  RELATIONSHIP_COLORS,
  RELATIONSHIP_TYPES,
  type RelationshipTypeValue,
} from "@/lib/constants";
import { formatNumber } from "@/lib/format";
import { LAYOUT_MODES, LAYOUT_MODE_HINTS, LAYOUT_MODE_LABELS } from "@/lib/graph-layout";
import { cn } from "@/lib/utils";
import { MAX_GRAPH_DEPTH, MIN_GRAPH_DEPTH, useGraphStore } from "@/stores/graphStore";
import type { GraphDirection } from "@/types";

/* -------------------------------------------------------------------------- */
/* Copy                                                                       */
/* -------------------------------------------------------------------------- */

/**
 * Direction labels.
 *
 * Named after the *question*, not the graph theory: a reader wants "what breaks if I change
 * this", not "predecessors". The API's own words are in the tooltip.
 */
const DIRECTION_OPTIONS: readonly {
  value: GraphDirection;
  label: string;
  hint: string;
}[] = [
  {
    value: "in",
    label: "Dependents",
    hint: "What breaks if the root changes — a reverse walk along dependent → dependency edges.",
  },
  { value: "both", label: "Both", hint: "The whole neighbourhood, budget split between the two directions." },
  {
    value: "out",
    label: "Dependencies",
    hint: "What the root relies on — the safe-to-refactor question.",
  },
];

/** Past this many drawn nodes the picture stops being readable, truncated or not. */
export const CROWDED_NODE_COUNT = 300;

/* -------------------------------------------------------------------------- */
/* Segmented control                                                          */
/* -------------------------------------------------------------------------- */

interface SegmentProps {
  /** `true` renders the pressed state. */
  active: boolean;
  disabled?: boolean;
  label: string;
  hint?: string;
  onSelect: () => void;
}

/**
 * One button in a segmented group.
 *
 * A real `<button>` with `aria-pressed`, not a radio: these are immediate actions on the
 * view, and a radio group would promise a form that never gets submitted.
 */
function Segment({ active, disabled = false, label, hint, onSelect }: SegmentProps): React.JSX.Element {
  const button = (
    <button
      type="button"
      aria-pressed={active}
      disabled={disabled}
      onClick={onSelect}
      className={cn(
        "h-6 rounded px-2 text-[11px] font-medium transition-colors",
        "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
        "disabled:pointer-events-none disabled:opacity-50",
        active
          ? "bg-background text-foreground shadow-sm"
          : "text-muted-foreground hover:text-foreground",
      )}
    >
      {label}
    </button>
  );
  return hint === undefined ? button : <SimpleTooltip label={hint}>{button}</SimpleTooltip>;
}

/** The grey trough a segmented group sits in. */
function SegmentGroup({
  label,
  children,
}: {
  label: string;
  children: React.ReactNode;
}): React.JSX.Element {
  return (
    <div
      role="group"
      aria-label={label}
      className="flex items-center gap-0.5 rounded-md bg-muted p-0.5"
    >
      {children}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Props for {@link GraphControls}. */
export interface GraphControlsProps {
  /** `GraphResponse.stats` from the base slice — `total_nodes`, `node_limit`, … */
  stats?: Record<string, number>;
  /** `GraphResponse.truncated`: the walk hit the node cap. */
  truncated?: boolean;
  /**
   * Nodes in the slice on screen — the merged response, before the canvas filters edges.
   *
   * Deliberately the *slice* count rather than the drawn count: the page knows the slice,
   * the canvas knows the drawing, and a number that needed a round trip through a child to
   * be exact is not worth the extra render. The counter therefore reads "N of M symbols",
   * which is the sentence the truncation banner continues.
   */
  sliceNodeCount: number;
  /** Symbols in the repository's latest index — `stats.total_nodes`. */
  repositoryNodeCount?: number;
  /** A request is in flight. */
  isFetching?: boolean;
  /** Zoom and pan so everything fits. */
  onFitView?: () => void;
  /** Whether the graph is currently filling the screen. */
  expanded?: boolean;
  /** Toggle the full-screen graph. Omit to hide the control. */
  onToggleExpand?: () => void;
  /** Re-request the current slice. */
  onRefresh?: () => void;
  onExportPng?: () => void;
  onExportJson?: () => void;
  /** Drop the root and every expansion, back to the whole-repository slice. */
  onResetRoot?: () => void;
  className?: string;
}

export function GraphControls({
  stats,
  truncated = false,
  sliceNodeCount,
  repositoryNodeCount,
  isFetching = false,
  onFitView,
  expanded = false,
  onToggleExpand,
  onRefresh,
  onExportPng,
  onExportJson,
  onResetRoot,
  className,
}: GraphControlsProps): React.JSX.Element {
  const depth = useGraphStore((state) => state.depth);
  const setDepth = useGraphStore((state) => state.setDepth);
  const direction = useGraphStore((state) => state.direction);
  const setDirection = useGraphStore((state) => state.setDirection);
  const relationshipTypes = useGraphStore((state) => state.relationshipTypes);
  const toggleRelationshipType = useGraphStore((state) => state.toggleRelationshipType);
  const resetRelationshipTypes = useGraphStore((state) => state.resetRelationshipTypes);
  const layoutMode = useGraphStore((state) => state.layoutMode);
  const setLayoutMode = useGraphStore((state) => state.setLayoutMode);
  const focusMode = useGraphStore((state) => state.focusMode);
  const setFocusMode = useGraphStore((state) => state.setFocusMode);
  const includeFiles = useGraphStore((state) => state.includeFiles);
  const setIncludeFiles = useGraphStore((state) => state.setIncludeFiles);
  const selectedNodeId = useGraphStore((state) => state.selectedNodeId);
  const rootNodeId = useGraphStore((state) => state.rootNodeId);

  const enabled = React.useMemo(() => new Set<string>(relationshipTypes), [relationshipTypes]);
  const hasRoot = rootNodeId !== null;
  const noRootHint = "Pick a root first — double-click a node, or search for a symbol.";

  const handleDepthChange = React.useCallback(
    (event: React.ChangeEvent<HTMLInputElement>) => {
      setDepth(Number(event.target.value));
    },
    [setDepth],
  );

  /* ---- The truncation guard ------------------------------------------- */

  const totalInRepository = repositoryNodeCount ?? stats?.total_nodes;
  const drawnByApi = stats?.node_count;
  const omitted =
    totalInRepository !== undefined && drawnByApi !== undefined
      ? Math.max(0, totalInRepository - drawnByApi)
      : undefined;
  const nodeLimit = stats?.node_limit;
  const isCrowded = !truncated && sliceNodeCount > CROWDED_NODE_COUNT;

  return (
    <div className={cn("space-y-2", className)}>
      {/* Toolbar --------------------------------------------------------- */}
      <div
        role="group"
        aria-label="Graph controls"
        className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border border-border bg-card px-3 py-2"
      >
        {/* Depth ------------------------------------------------------- */}
        <div className="flex items-center gap-2">
          <Label
            htmlFor="graph-depth"
            className={cn("text-[11px] text-muted-foreground", !hasRoot && "opacity-50")}
          >
            Depth
          </Label>
          <SimpleTooltip
            label={
              hasRoot
                ? `Hops to follow from the root, ${String(MIN_GRAPH_DEPTH)}–${String(MAX_GRAPH_DEPTH)}.`
                : noRootHint
            }
          >
            <span className="flex items-center gap-2">
              <input
                id="graph-depth"
                type="range"
                min={MIN_GRAPH_DEPTH}
                max={MAX_GRAPH_DEPTH}
                step={1}
                value={depth}
                disabled={!hasRoot}
                onChange={handleDepthChange}
                aria-describedby="graph-depth-value"
                className="h-1.5 w-24 cursor-pointer accent-primary disabled:cursor-not-allowed disabled:opacity-50"
              />
              <span
                id="graph-depth-value"
                className={cn(
                  "w-3 text-[11px] font-medium tabular-nums text-foreground",
                  !hasRoot && "opacity-50",
                )}
              >
                {depth}
              </span>
            </span>
          </SimpleTooltip>
        </div>

        <Separator orientation="vertical" className="h-5" />

        {/* Direction --------------------------------------------------- */}
        <SegmentGroup label="Walk direction">
          {DIRECTION_OPTIONS.map((option) => (
            <Segment
              key={option.value}
              label={option.label}
              hint={hasRoot ? option.hint : noRootHint}
              active={direction === option.value}
              disabled={!hasRoot}
              onSelect={() => {
                setDirection(option.value);
              }}
            />
          ))}
        </SegmentGroup>

        <Separator orientation="vertical" className="h-5" />

        {/* Layout ------------------------------------------------------ */}
        <SegmentGroup label="Layout">
          {LAYOUT_MODES.map((mode) => (
            <Segment
              key={mode}
              label={LAYOUT_MODE_LABELS[mode]}
              hint={LAYOUT_MODE_HINTS[mode]}
              active={layoutMode === mode}
              onSelect={() => {
                setLayoutMode(mode);
              }}
            />
          ))}
        </SegmentGroup>

        <Separator orientation="vertical" className="h-5" />

        {/* Focus mode -------------------------------------------------- */}
        <SimpleTooltip
          label={
            selectedNodeId === null
              ? "Select a node first: focus mode hides everything it cannot reach."
              : "Hide every node not reachable from the selection."
          }
        >
          <span className="flex items-center gap-2">
            <Switch
              id="graph-focus-mode"
              checked={focusMode}
              disabled={selectedNodeId === null}
              onCheckedChange={setFocusMode}
            />
            <Label
              htmlFor="graph-focus-mode"
              className={cn(
                "text-[11px] text-muted-foreground",
                selectedNodeId === null && "opacity-50",
              )}
            >
              Focus
            </Label>
          </span>
        </SimpleTooltip>

        {/* Files ------------------------------------------------------- */}
        <SimpleTooltip label="Add a node per file, joined to the symbols it declares.">
          <span className="flex items-center gap-2">
            <Switch id="graph-include-files" checked={includeFiles} onCheckedChange={setIncludeFiles} />
            <Label htmlFor="graph-include-files" className="text-[11px] text-muted-foreground">
              Files
            </Label>
          </span>
        </SimpleTooltip>

        {/* Actions ----------------------------------------------------- */}
        <div className="ml-auto flex items-center gap-1">
          {hasRoot && onResetRoot !== undefined ? (
            <SimpleTooltip label="Back to the whole-repository slice.">
              <Button variant="ghost" size="sm" onClick={onResetRoot}>
                <Undo2 className="size-3.5" aria-hidden="true" />
                Whole repo
              </Button>
            </SimpleTooltip>
          ) : null}

          <SimpleTooltip label="Fit the graph to the viewport.">
            <Button variant="ghost" size="icon" onClick={onFitView} aria-label="Fit graph to view">
              <Maximize2 className="size-4" aria-hidden="true" />
            </Button>
          </SimpleTooltip>

          {onToggleExpand === undefined ? null : (
            <SimpleTooltip
              label={
                expanded
                  ? "Exit full screen (Esc)."
                  : "Fill the screen with the graph. Large repositories are far easier to read."
              }
            >
              <Button
                variant={expanded ? "default" : "outline"}
                size="sm"
                onClick={onToggleExpand}
                aria-pressed={expanded}
              >
                {expanded ? (
                  <Shrink className="size-3.5" aria-hidden="true" />
                ) : (
                  <Expand className="size-3.5" aria-hidden="true" />
                )}
                {expanded ? "Exit" : "Expand"}
              </Button>
            </SimpleTooltip>
          )}

          <SimpleTooltip label="Re-request this slice.">
            <Button
              variant="ghost"
              size="icon"
              onClick={onRefresh}
              aria-label="Refresh the graph"
              disabled={isFetching}
            >
              <RefreshCw
                className={cn("size-4", isFetching && "animate-spin")}
                aria-hidden="true"
              />
            </Button>
          </SimpleTooltip>

          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="outline" size="sm">
                <Download className="size-3.5" aria-hidden="true" />
                Export
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuLabel>Export what is drawn</DropdownMenuLabel>
              <DropdownMenuSeparator />
              <DropdownMenuItem onSelect={onExportPng} disabled={sliceNodeCount === 0}>
                <ImageIcon className="size-4" aria-hidden="true" />
                PNG image
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={onExportJson} disabled={sliceNodeCount === 0}>
                <FileJson className="size-4" aria-hidden="true" />
                JSON slice
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </div>

      {/* Relationship toggles ------------------------------------------- */}
      <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Relationship types">
        <span className="text-[11px] text-muted-foreground">Edges</span>
        {RELATIONSHIP_TYPES.map((type: RelationshipTypeValue) => {
          const isOn = enabled.has(type);
          return (
            <button
              key={type}
              type="button"
              aria-pressed={isOn}
              onClick={() => {
                toggleRelationshipType(type);
              }}
              className={cn(
                "inline-flex h-6 items-center gap-1.5 rounded-md border px-2 text-[11px] font-medium transition-colors",
                "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
                isOn
                  ? RELATIONSHIP_COLORS[type].badge
                  : "border-border bg-transparent text-muted-foreground hover:text-foreground",
              )}
            >
              <span
                aria-hidden="true"
                className={cn("size-1.5 rounded-full", isOn ? "opacity-100" : "opacity-30")}
                style={{ backgroundColor: RELATIONSHIP_COLORS[type].stroke }}
              />
              {RELATIONSHIP_COLORS[type].label}
            </button>
          );
        })}
        {relationshipTypes.length === RELATIONSHIP_TYPES.length ? null : (
          <Button variant="ghost" size="sm" onClick={resetRelationshipTypes}>
            Show all
          </Button>
        )}
        <span className="ml-auto text-[11px] tabular-nums text-muted-foreground">
          {totalInRepository === undefined || totalInRepository <= sliceNodeCount
            ? `${formatNumber(sliceNodeCount)} symbols`
            : `${formatNumber(sliceNodeCount)} of ${formatNumber(totalInRepository)} symbols`}
        </span>
      </div>

      {/* Node-count guard ----------------------------------------------- */}
      {truncated ? (
        <Alert variant="warning">
          <AlertTriangle aria-hidden="true" />
          <AlertTitle>
            {omitted === undefined || omitted === 0
              ? "This graph was truncated"
              : `${formatNumber(omitted)} nodes were left out`}
          </AlertTitle>
          <AlertDescription>
            {totalInRepository === undefined || drawnByApi === undefined
              ? "The walk stopped at the API's node cap, so this is a slice rather than the whole graph."
              : `The walk stopped at ${formatNumber(nodeLimit ?? drawnByApi)} nodes; this repository has ${formatNumber(totalInRepository)}. `}
            To narrow it: double-click a node to walk from there, lower the depth, or switch
            off relationship types you are not reading.
          </AlertDescription>
        </Alert>
      ) : null}

      {isCrowded ? (
        <Alert>
          <Crosshair aria-hidden="true" />
          <AlertTitle>{`${formatNumber(sliceNodeCount)} nodes is a lot to read`}</AlertTitle>
          <AlertDescription>
            Nothing was truncated — this really is the slice. Double-click a node to walk from
            it, or select one and turn on focus mode to hide everything it cannot reach.
          </AlertDescription>
        </Alert>
      ) : null}
    </div>
  );
}
GraphControls.displayName = "GraphControls";

export default GraphControls;
