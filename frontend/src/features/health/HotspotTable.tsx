/* eslint-disable react-refresh/only-export-components -- `hotspotReasons` is the client-side rationale the API does not ship; it belongs beside the table that renders it, and the PR and architecture surfaces reuse it. */
/**
 * The hotspot table: every ranked file, sortable on the column you are arguing about.
 *
 * `GET /repositories/{id}/hotspots` arrives ranked by `hotspot_score` descending, which is
 * the right default and the wrong *only* option — "which of these is most depended on?" and
 * "which changes most often?" are separate questions with separate answers, and both come up
 * in the same conversation. Every numeric column therefore sorts, and the header reports its
 * state through `aria-sort` so the answer is available without sight of the arrow.
 *
 * ## Reasons
 *
 * `HotspotRead` carries no `reasons` field — only the raw signals (`complexity`, `churn_30d`,
 * `fan_in`, `commit_count`, `author_count`, `loc`). {@link hotspotReasons} turns those into
 * the sentences a reviewer would say out loud, and they appear on hover over the path. This
 * is presentation, not scoring: the ranking is still entirely the backend's.
 */

import { ArrowDown, ArrowUp, ChevronsUpDown, Flame } from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { LanguageDot } from "@/components/common/LanguageDot";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCaption,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatNumber, formatRelativeTime, truncateMiddle } from "@/lib/format";
import { riskLevelFromScore, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { Hotspot, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Reasons                                                                    */
/* -------------------------------------------------------------------------- */

/** Above this, complexity is worth mentioning on its own. */
const COMPLEXITY_NOTABLE = 20;

/** Above this, a file is churning enough for the churn to be the story. */
const CHURN_NOTABLE = 8;

/** Above this, a file is central enough that changing it is a broadcast. */
const FAN_IN_NOTABLE = 10;

/** Above this, the file has enough hands on it for coordination to be a cost. */
const AUTHOR_NOTABLE = 3;

/**
 * Human-readable reasons a file is on the hotspot list.
 *
 * Derived from the row's own signals, ordered by how much they should worry a reviewer.
 * Never empty: a file with unremarkable signals still says why it ranked.
 */
export function hotspotReasons(hotspot: Hotspot): string[] {
  const reasons: string[] = [];
  const complexity = hotspot.complexity ?? 0;
  const churn30 = hotspot.churn_30d ?? 0;
  const churn90 = hotspot.churn_90d ?? 0;
  const fanIn = hotspot.fan_in ?? 0;
  const fanOut = hotspot.fan_out ?? 0;
  const authors = hotspot.author_count ?? 0;
  const commits = hotspot.commit_count ?? 0;
  const loc = hotspot.loc ?? 0;

  if (complexity >= COMPLEXITY_NOTABLE) {
    reasons.push(
      `Cyclomatic complexity ${formatNumber(complexity)} — dense branching makes review unreliable.`,
    );
  }
  if (churn30 >= CHURN_NOTABLE) {
    reasons.push(`${formatNumber(churn30)} changes in the last 30 days — it will not settle.`);
  } else if (churn90 >= CHURN_NOTABLE) {
    reasons.push(`${formatNumber(churn90)} changes in the last 90 days.`);
  }
  if (fanIn >= FAN_IN_NOTABLE) {
    reasons.push(`${formatNumber(fanIn)} symbols depend on it — a change here travels.`);
  }
  if (fanOut >= FAN_IN_NOTABLE) {
    reasons.push(`It reaches ${formatNumber(fanOut)} other symbols, so it is hard to test alone.`);
  }
  if (authors >= AUTHOR_NOTABLE) {
    reasons.push(`${formatNumber(authors)} authors have touched it — no single owner.`);
  }
  if (complexity >= COMPLEXITY_NOTABLE && churn30 >= CHURN_NOTABLE) {
    reasons.push("High complexity and high churn together: the classic defect quadrant.");
  }

  if (reasons.length === 0) {
    reasons.push(
      `Ranked on ${formatNumber(commits)} commits across ${formatNumber(loc)} lines; no single signal dominates.`,
    );
  }
  return reasons;
}

/* -------------------------------------------------------------------------- */
/* Sorting                                                                    */
/* -------------------------------------------------------------------------- */

type SortKey = "path" | "complexity" | "churn_30d" | "fan_in" | "hotspot_score";
type SortDirection = "asc" | "desc";

/** Which column the table is ordered by, and which way. */
interface SortState {
  key: SortKey;
  direction: SortDirection;
}

interface ColumnSpec {
  readonly key: SortKey;
  readonly label: string;
  readonly hint: string;
  readonly numeric: boolean;
}

const COLUMNS: readonly ColumnSpec[] = [
  { key: "path", label: "File", hint: "Repository-relative path", numeric: false },
  { key: "complexity", label: "Complexity", hint: "Cyclomatic complexity", numeric: true },
  { key: "churn_30d", label: "Changes", hint: "Commits touching it in 30 days", numeric: true },
  { key: "fan_in", label: "Dependents", hint: "Symbols that depend on it", numeric: true },
  { key: "hotspot_score", label: "Score", hint: "Combined hotspot score, 0–100", numeric: true },
];

function numericValue(hotspot: Hotspot, key: Exclude<SortKey, "path">): number {
  switch (key) {
    case "complexity":
      return hotspot.complexity ?? 0;
    case "churn_30d":
      return hotspot.churn_30d ?? 0;
    case "fan_in":
      return hotspot.fan_in ?? 0;
    case "hotspot_score":
      return hotspot.hotspot_score ?? 0;
  }
}

function sortHotspots(
  hotspots: readonly Hotspot[],
  key: SortKey,
  direction: SortDirection,
): Hotspot[] {
  const sign = direction === "asc" ? 1 : -1;
  return [...hotspots].sort((left, right) => {
    if (key === "path") {
      return sign * left.path.localeCompare(right.path);
    }
    const delta = numericValue(left, key) - numericValue(right, key);
    // Ties fall back to the path so the order is stable across re-renders.
    return delta === 0 ? left.path.localeCompare(right.path) : sign * delta;
  });
}

/** Sortable header cell. A real `<button>`, so it is reachable and announced. */
function SortableHead({
  column,
  active,
  direction,
  onSort,
}: {
  column: ColumnSpec;
  active: boolean;
  direction: SortDirection;
  onSort: (key: SortKey) => void;
}): React.JSX.Element {
  const Icon = !active ? ChevronsUpDown : direction === "asc" ? ArrowUp : ArrowDown;

  return (
    <TableHead
      aria-sort={active ? (direction === "asc" ? "ascending" : "descending") : "none"}
      className={column.numeric ? "text-right" : undefined}
    >
      <SimpleTooltip label={column.hint} side="top">
        <button
          type="button"
          onClick={() => {
            onSort(column.key);
          }}
          className={cn(
            "inline-flex items-center gap-1 rounded-sm text-xs font-medium uppercase tracking-wide",
            "transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            active ? "text-foreground" : "text-muted-foreground",
            column.numeric && "flex-row-reverse",
          )}
        >
          <Icon
            className={cn("size-3 shrink-0", active ? "opacity-100" : "opacity-40")}
            aria-hidden="true"
          />
          {column.label}
        </button>
      </SimpleTooltip>
    </TableHead>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

export interface HotspotTableProps {
  /** `GET /repositories/{id}/hotspots`. */
  hotspots: Hotspot[] | undefined;
  /** The hotspot request is in flight and nothing is cached yet. */
  isLoading?: boolean;
  /** Why the hotspots could not be read, if they could not. */
  error?: unknown;
  /** Re-read the hotspot list. */
  onRetry?: () => void;
  /**
   * Rows shown before the "Show all" control appears. `0` shows everything.
   * Default `10`.
   */
  limit?: number;
  /**
   * Owning repository. When given, each path links to the code explorer with
   * `?path=<file>`; without it the paths render as plain text.
   */
  repositoryId?: UUID;
  className?: string;
}

export function HotspotTable({
  hotspots,
  isLoading = false,
  error,
  onRetry,
  limit = 10,
  repositoryId,
  className,
}: HotspotTableProps): React.JSX.Element {
  const [sort, setSort] = React.useState<SortState>({ key: "hotspot_score", direction: "desc" });
  const [expanded, setExpanded] = React.useState(false);

  // Same column toggles direction; a new column starts in the direction that reads as
  // "worst first" — descending for the numbers, ascending for the path.
  const handleSort = React.useCallback((key: SortKey) => {
    setSort((previous) =>
      previous.key === key
        ? { key, direction: previous.direction === "asc" ? "desc" : "asc" }
        : { key, direction: key === "path" ? "asc" : "desc" },
    );
  }, []);

  const { key: sortKey, direction } = sort;

  const rows = React.useMemo(
    () => sortHotspots(hotspots ?? [], sortKey, direction),
    [hotspots, sortKey, direction],
  );

  const collapsible = limit > 0 && rows.length > limit;
  const visible = collapsible && !expanded ? rows.slice(0, limit) : rows;

  return (
    <Card className={cn("flex flex-col", className)}>
      <CardHeader className="pb-2">
        <CardTitle className="text-sm">Hotspots</CardTitle>
        <CardDescription>
          Files that combine complexity, churn and centrality. Hover a path for the reasons.
        </CardDescription>
      </CardHeader>

      <CardContent className="flex flex-1 flex-col gap-3">
        {error !== undefined && error !== null ? (
          <ErrorState error={error} size="sm" title="Hotspots unavailable" onRetry={onRetry} />
        ) : isLoading ? (
          <div className="space-y-2" role="status" aria-label="Loading hotspots">
            <Skeleton className="h-8 w-full" />
            {[0, 1, 2, 3, 4, 5].map((index) => (
              <Skeleton key={index} className="h-9 w-full" />
            ))}
          </div>
        ) : rows.length === 0 ? (
          <EmptyState
            icon={Flame}
            size="sm"
            bordered={false}
            title="No hotspots"
            description="Either this repository has not been indexed yet, or nothing in it combines complexity with churn."
          />
        ) : (
          <>
            <Table containerClassName="max-h-[32rem]">
              <TableCaption className="sr-only">
                Hotspot files, sorted by {sortKey.replace("_", " ")}{" "}
                {direction === "asc" ? "ascending" : "descending"}.
              </TableCaption>
              <TableHeader sticky>
                <TableRow>
                  {COLUMNS.map((column) => (
                    <SortableHead
                      key={column.key}
                      column={column}
                      active={column.key === sortKey}
                      direction={direction}
                      onSort={handleSort}
                    />
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {visible.map((hotspot) => {
                  const reasons = hotspotReasons(hotspot);
                  const tone = riskTone(
                    hotspot.risk_level ?? riskLevelFromScore(hotspot.hotspot_score),
                  );
                  const label = (
                    <span className="block space-y-1">
                      <span className="block break-all font-mono text-[11px]">{hotspot.path}</span>
                      <span className="block border-t border-border/60 pt-1">
                        {reasons.map((reason) => (
                          <span key={reason} className="block">
                            &middot; {reason}
                          </span>
                        ))}
                      </span>
                      {hotspot.last_modified_at === undefined ||
                      hotspot.last_modified_at === null ? null : (
                        <span className="block text-muted-foreground">
                          Last changed {formatRelativeTime(hotspot.last_modified_at)}.
                        </span>
                      )}
                    </span>
                  );

                  return (
                    <TableRow key={hotspot.path}>
                      <TableCell className="max-w-0">
                        <SimpleTooltip label={label} side="top" align="start">
                          <span className="flex min-w-0 items-center gap-2">
                            <LanguageDot language={hotspot.language} size="sm" />
                            {repositoryId === undefined ? (
                              <span className="truncate font-mono text-xs text-foreground">
                                {truncateMiddle(hotspot.path, 56)}
                              </span>
                            ) : (
                              <Link
                                to={`${repositorySectionPath(repositoryId, "code")}?path=${encodeURIComponent(hotspot.path)}`}
                                className="truncate rounded-sm font-mono text-xs text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                              >
                                {truncateMiddle(hotspot.path, 56)}
                              </Link>
                            )}
                          </span>
                        </SimpleTooltip>
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs tabular-nums">
                        {formatNumber(hotspot.complexity ?? 0)}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs tabular-nums">
                        {formatNumber(hotspot.churn_30d ?? 0)}
                      </TableCell>
                      <TableCell className="text-right font-mono text-xs tabular-nums">
                        {formatNumber(hotspot.fan_in ?? 0)}
                      </TableCell>
                      <TableCell className="text-right">
                        <span className="inline-flex items-center gap-1.5">
                          <span
                            aria-hidden="true"
                            className={cn("size-1.5 rounded-full", tone.dot)}
                          />
                          <span className={cn("font-mono text-xs tabular-nums", tone.text)}>
                            {formatNumber(hotspot.hotspot_score ?? 0, 0)}
                          </span>
                        </span>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>

            {collapsible ? (
              <div className="flex items-center justify-between gap-3">
                <p className="text-xs text-muted-foreground">
                  Showing {formatNumber(visible.length)} of {formatNumber(rows.length)} files.
                </p>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => {
                    setExpanded((previous) => !previous);
                  }}
                >
                  {expanded ? "Show fewer" : "Show all"}
                </Button>
              </div>
            ) : null}
          </>
        )}
      </CardContent>
    </Card>
  );
}

export default HotspotTable;
