/* eslint-disable react-refresh/only-export-components -- the three row adapters are exported
   beside the list because they define what a row *is*; `ImpactResults` builds rows from three
   different API shapes and this is the one place that knows how each maps. */
/**
 * One group of the fallout, as a list of links into the code explorer.
 *
 * The impact API answers with four differently-shaped collections — `GraphNode[]` for
 * dependents and dependencies, `Endpoint[]` for affected routes, `Symbol[]` for affected tests
 * — and a reader wants the same three things from every one of them: what it is, where it
 * lives, and a way to go and read it. So they are normalised into {@link ImpactedRow} by the
 * three adapters here, and rendered by one component.
 *
 * Every row is a real link (`codeExplorerPath`, the app-wide `?path=&line=&symbol=` contract),
 * not a click handler: middle-click, ⌘-click and "copy link address" all work, which is what a
 * developer does with a list of files to go and look at.
 *
 * ## Depth is the ranking
 *
 * Rows are ordered by depth and then by fan-in, so the symbols that break first and reach
 * furthest are at the top. Long groups are cut to {@link DEFAULT_VISIBLE} with an explicit
 * "show all" rather than a scrollbar, because a count of 340 is itself the finding.
 */

import {
  ChevronDown,
  FlaskConical,
  Globe,
  Radar,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { codeExplorerPath } from "@/components/layout/CommandPalette";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { symbolTypeIcon, symbolTypeLabel } from "@/features/code-explorer/SymbolOutline";
import { formatNumber } from "@/lib/format";
import { riskLevelFromScore, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { CodeSymbol, Endpoint, GraphNode, UUID } from "@/types";

/* ========================================================================== */
/* Rows                                                                       */
/* ========================================================================== */

/** How a row is tinted: a named category, or the risk ramp. */
export type ImpactedRowTone = "symbol" | "endpoint" | "test";

/** One normalised row of fallout. */
export interface ImpactedRow {
  /** React key. Node ids and endpoint `method path` pairs are both unique per result. */
  readonly key: string;
  /** The primary label — a qualified name, or `GET /voyages/{id}`. */
  readonly title: string;
  /** Where it lives: a repository-relative path, with a line when one is known. */
  readonly subtitle: string;
  /** Deep-link target. `null` when the API did not report a file. */
  readonly path: string | null;
  readonly line: number | null;
  readonly symbolId: UUID | null;
  /** Hops from the root, when the row came from a traversal. */
  readonly depth: number | null;
  readonly fanIn: number | null;
  /** Short kind label for the trailing badge. */
  readonly kindLabel: string;
  readonly icon: LucideIcon;
  readonly tone: ImpactedRowTone;
  /** `0..100` risk contribution, used to tint the dot. */
  readonly risk: number | null;
}

/**
 * A graph node — the shape `dependents` and `dependencies` arrive in.
 *
 * A node's `id` is `"{file_path}::{qualified_name}"`, which is not a symbol UUID, so the row
 * links by path and line and lets the explorer resolve the symbol from the file's own list.
 */
export function graphNodeRow(node: GraphNode): ImpactedRow {
  return {
    key: node.id,
    title: node.qualified_name === "" ? node.label : node.qualified_name,
    subtitle: node.file_path,
    path: node.file_path === "" ? null : node.file_path,
    line: null,
    symbolId: null,
    depth: node.depth ?? null,
    fanIn: node.fan_in ?? null,
    kindLabel: symbolTypeLabel(node.type),
    icon: node.type === "api_endpoint" ? Globe : symbolTypeIcon(node.type),
    tone: node.type === "api_endpoint" ? "endpoint" : "symbol",
    risk: node.risk ?? null,
  };
}

/** An HTTP route in the fallout. */
export function endpointRow(endpoint: Endpoint): ImpactedRow {
  return {
    key: `${endpoint.method} ${endpoint.path} ${endpoint.file_path}`,
    title: `${endpoint.method.toUpperCase()} ${endpoint.path}`,
    subtitle:
      endpoint.line === undefined || endpoint.line === 0
        ? endpoint.file_path
        : `${endpoint.file_path}:${String(endpoint.line)}`,
    path: endpoint.file_path === "" ? null : endpoint.file_path,
    line: endpoint.line === undefined || endpoint.line === 0 ? null : endpoint.line,
    symbolId: endpoint.symbol_id ?? null,
    depth: null,
    fanIn: null,
    kindLabel: endpoint.framework,
    icon: Globe,
    tone: "endpoint",
    risk: null,
  };
}

/** A test that covers something in the fallout. */
export function symbolRow(symbol: CodeSymbol, tone: ImpactedRowTone = "test"): ImpactedRow {
  const path = symbol.file_path ?? null;
  const line = symbol.start_line === undefined || symbol.start_line === 0 ? null : symbol.start_line;
  return {
    key: symbol.id,
    title: symbol.qualified_name,
    subtitle: path === null ? symbolTypeLabel(symbol.type) : line === null ? path : `${path}:${String(line)}`,
    path,
    line,
    symbolId: symbol.id,
    depth: null,
    fanIn: null,
    kindLabel: symbolTypeLabel(symbol.type),
    icon: tone === "test" ? FlaskConical : symbolTypeIcon(symbol.type),
    tone,
    risk: null,
  };
}

/** Depth first, then the widest reach — the order a reviewer would read them in. */
export function sortImpactedRows(rows: readonly ImpactedRow[]): ImpactedRow[] {
  return [...rows].sort((left, right) => {
    const byDepth = (left.depth ?? 99) - (right.depth ?? 99);
    if (byDepth !== 0) {
      return byDepth;
    }
    const byFanIn = (right.fanIn ?? 0) - (left.fanIn ?? 0);
    if (byFanIn !== 0) {
      return byFanIn;
    }
    return left.title.localeCompare(right.title);
  });
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

/** Rows shown before the group is cut. */
export const DEFAULT_VISIBLE = 25;

const TONE_DOT: Record<ImpactedRowTone, string> = {
  symbol: "bg-muted-foreground",
  endpoint: "bg-chart-3",
  test: "bg-chart-2",
};

/** Props for {@link ImpactedList}. */
export interface ImpactedListProps {
  repositoryId: UUID;
  /** Group heading, e.g. "Direct dependents". */
  title: string;
  /** One sentence saying what membership in this group means. */
  description: string;
  rows: readonly ImpactedRow[];
  /** What to say when the group is empty. Empty is often the good news. */
  emptyLabel: string;
  icon?: LucideIcon;
  /** Rows to show before the cut. Default {@link DEFAULT_VISIBLE}. */
  visible?: number;
  className?: string;
}

export function ImpactedList({
  repositoryId,
  title,
  description,
  rows,
  emptyLabel,
  icon: Icon = Radar,
  visible = DEFAULT_VISIBLE,
  className,
}: ImpactedListProps): React.JSX.Element {
  const [expanded, setExpanded] = React.useState(false);
  const ordered = React.useMemo(() => sortImpactedRows(rows), [rows]);
  const shown = expanded ? ordered : ordered.slice(0, visible);
  const hidden = ordered.length - shown.length;

  return (
    <section
      className={cn("rounded-lg border border-border bg-card", className)}
      aria-label={title}
    >
      <header className="flex items-start gap-2 border-b border-border px-3 py-2">
        <Icon aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
        <div className="min-w-0 flex-1">
          <h3 className="text-sm font-medium text-card-foreground">{title}</h3>
          <p className="text-[11px] leading-relaxed text-muted-foreground">{description}</p>
        </div>
        <span className="shrink-0 font-mono text-sm tabular-nums text-foreground">
          {formatNumber(ordered.length)}
        </span>
      </header>

      {ordered.length === 0 ? (
        <p className="px-3 py-4 text-xs leading-relaxed text-muted-foreground">{emptyLabel}</p>
      ) : (
        <>
          <ul className="divide-y divide-border/60">
            {shown.map((row) => {
              const RowIcon = row.icon;
              const tone = row.risk === null ? null : riskTone(riskLevelFromScore(row.risk));
              const body = (
                <>
                  <span
                    aria-hidden="true"
                    className={cn("size-1.5 shrink-0 rounded-full", TONE_DOT[row.tone])}
                  />
                  <RowIcon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-mono text-xs text-foreground">
                      {row.title}
                    </span>
                    <span className="block truncate font-mono text-[10px] text-muted-foreground">
                      {row.subtitle}
                    </span>
                  </span>
                  {row.depth === null ? null : (
                    <Badge variant="outline" className="shrink-0 font-mono text-[10px]">
                      {row.depth === 1 ? "1 hop" : `${formatNumber(row.depth)} hops`}
                    </Badge>
                  )}
                  {row.fanIn === null || row.fanIn === 0 ? null : (
                    <span
                      title="Fan-in: how many symbols depend on this one"
                      className={cn(
                        "shrink-0 font-mono text-[10px] tabular-nums",
                        tone === null ? "text-muted-foreground" : tone.text,
                      )}
                    >
                      ↧{formatNumber(row.fanIn)}
                    </span>
                  )}
                  <span className="hidden shrink-0 text-[10px] text-muted-foreground sm:inline">
                    {row.kindLabel}
                  </span>
                </>
              );

              return (
                <li key={row.key}>
                  {row.path === null ? (
                    <span className="flex items-center gap-2 px-3 py-1.5">{body}</span>
                  ) : (
                    <Link
                      to={codeExplorerPath(repositoryId, {
                        path: row.path,
                        line: row.line,
                        symbolId: row.symbolId,
                      })}
                      className="flex items-center gap-2 px-3 py-1.5 hover:bg-accent/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                    >
                      {body}
                    </Link>
                  )}
                </li>
              );
            })}
          </ul>

          {hidden > 0 || expanded ? (
            <div className="border-t border-border px-2 py-1.5">
              <Button
                variant="ghost"
                size="sm"
                className="w-full justify-center text-xs"
                onClick={() => {
                  setExpanded((previous) => !previous);
                }}
              >
                <ChevronDown
                  aria-hidden="true"
                  className={cn("transition-transform", expanded && "rotate-180")}
                />
                {expanded ? "Show fewer" : `Show all ${formatNumber(ordered.length)}`}
              </Button>
            </div>
          ) : null}
        </>
      )}
    </section>
  );
}

export default ImpactedList;
