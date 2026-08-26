/**
 * Everything the index knows about one symbol.
 *
 * `GET /repositories/{id}/symbols/{symbolId}` answers with a `SymbolDetail`: the symbol, its
 * `metrics`, the `callers` and `callees` around it, the modules it `imports`, the HTTP
 * `endpoints` it backs and the `tests` that cover it. This pane renders that in the order a
 * reviewer reads it — *what is this*, *how complicated is it*, *who depends on it* — and every
 * neighbour is a link back into the editor, so following a call chain never leaves the screen.
 *
 * The pane is narrow by design, so the layout is a single scrolling column of labelled
 * sections rather than tabs: a tab strip would hide exactly the counts ("7 callers") that
 * decide whether a section is worth opening.
 *
 * ## Two sources for one symbol
 *
 * `fallback` is the row from `FileContent.symbols` that was clicked. It carries the name, type,
 * signature and span, which is enough to fill the header immediately; the detail request then
 * fills in metrics and neighbours underneath. Rendering the header from the fallback while the
 * detail is in flight is what keeps clicking through an outline from flashing a skeleton on
 * every step.
 */

import {
  ArrowDownRight,
  ArrowUpRight,
  FlaskConical,
  Globe,
  Import,
  MousePointerSquareDashed,
  Radar,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { CodeSnippet } from "@/components/common/CodeSnippet";
import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { symbolTypeIcon, symbolTypeLabel } from "@/features/code-explorer/SymbolOutline";
import { impactAnalysisPath } from "@/features/impact/ImpactForm";
import { useSymbol } from "@/hooks/useGraph";
import { fileName, formatNumber, formatPercent } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { CodeSymbol, Endpoint, SymbolMetrics, UUID } from "@/types";

/* ========================================================================== */
/* Metrics                                                                    */
/* ========================================================================== */

interface MetricRow {
  readonly label: string;
  readonly value: string;
  readonly hint: string;
  /** `true` when the figure is bad enough to be worth noticing. */
  readonly warn?: boolean;
}

/**
 * The metric rows worth showing, skipping the ones the analyzer did not compute.
 *
 * The thresholds are the ones the risk engine's complexity signal uses as its shape: a
 * cyclomatic complexity above 10 is the classic "needs splitting" line, nesting past 4 is
 * where a reader loses the thread, and a maintainability index under 65 is the Microsoft
 * convention for "moderate to low".
 */
function metricRows(metrics: SymbolMetrics | null | undefined): MetricRow[] {
  if (metrics === null || metrics === undefined) {
    return [];
  }
  const rows: MetricRow[] = [];
  const push = (
    label: string,
    value: number | undefined,
    hint: string,
    warn?: (value: number) => boolean,
  ): void => {
    if (value === undefined) {
      return;
    }
    rows.push({
      label,
      value: formatNumber(value),
      hint,
      warn: warn === undefined ? false : warn(value),
    });
  };

  push(
    "Cyclomatic",
    metrics.cyclomatic_complexity,
    "Independent paths through the body — one per branch. Above 10 is where a function usually wants splitting.",
    (value) => value > 10,
  );
  push(
    "Cognitive",
    metrics.cognitive_complexity,
    "How hard the control flow is to follow, weighting nesting more heavily than branching.",
    (value) => value > 15,
  );
  push("Lines", metrics.loc, "Lines of code in the symbol's span, comments excluded.");
  push(
    "Parameters",
    metrics.parameter_count,
    "Declared parameters. A long list is usually a missing object.",
    (value) => value > 5,
  );
  push(
    "Max nesting",
    metrics.max_nesting_depth,
    "Deepest block nesting inside the body.",
    (value) => value > 4,
  );
  push(
    "Fan-in",
    metrics.fan_in,
    "Symbols that depend on this one. High fan-in is what turns a small change into a wide one.",
  );
  push("Fan-out", metrics.fan_out, "Symbols this one depends on.");

  if (metrics.instability !== undefined) {
    rows.push({
      label: "Instability",
      value: formatPercent(metrics.instability, 0),
      hint: "fan-out / (fan-in + fan-out). Near 1 means this symbol is mostly a consumer; near 0 means other code is built on it.",
    });
  }
  if (metrics.maintainability_index !== undefined) {
    rows.push({
      label: "Maintainability",
      value: formatNumber(metrics.maintainability_index, 0),
      hint: "0–100 composite of volume, complexity and length. Under 65 is conventionally 'moderate to low'.",
      warn: metrics.maintainability_index < 65,
    });
  }
  return rows;
}

/* ========================================================================== */
/* Rows                                                                      */
/* ========================================================================== */

/** One neighbour symbol, as a clickable row. */
function SymbolRow({
  symbol,
  onOpen,
}: {
  symbol: CodeSymbol;
  onOpen: (symbol: CodeSymbol) => void;
}): React.JSX.Element {
  const Icon = symbolTypeIcon(symbol.type);
  const path = symbol.file_path ?? null;
  return (
    <li>
      <button
        type="button"
        onClick={() => {
          onOpen(symbol);
        }}
        className="flex w-full items-center gap-2 rounded-sm px-2 py-1 text-left hover:bg-accent/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
      >
        <Icon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
        <span className="min-w-0 flex-1">
          <span className="block truncate font-mono text-xs text-foreground">{symbol.name}</span>
          {path === null ? null : (
            <span className="block truncate font-mono text-[10px] text-muted-foreground">
              {fileName(path)}
              {symbol.start_line === undefined || symbol.start_line === 0
                ? ""
                : `:${String(symbol.start_line)}`}
            </span>
          )}
        </span>
      </button>
    </li>
  );
}

/** One HTTP route this symbol backs. */
function EndpointRow({ endpoint }: { endpoint: Endpoint }): React.JSX.Element {
  return (
    <li className="flex items-center gap-2 px-2 py-1">
      <Badge variant="outline" className="shrink-0 font-mono text-[10px] uppercase">
        {endpoint.method}
      </Badge>
      <span className="min-w-0 flex-1 truncate font-mono text-xs text-foreground">
        {endpoint.path}
      </span>
      <span className="shrink-0 font-mono text-[10px] text-muted-foreground">
        {endpoint.framework}
      </span>
    </li>
  );
}

/** A labelled, collapsible group with its count in the trigger. */
function Section({
  title,
  count,
  icon: Icon,
  hint,
  defaultOpen = false,
  emptyLabel,
  children,
}: {
  title: string;
  count: number;
  icon: LucideIcon;
  hint: string;
  defaultOpen?: boolean;
  emptyLabel: string;
  children: React.ReactNode;
}): React.JSX.Element {
  const [open, setOpen] = React.useState(defaultOpen && count > 0);
  return (
    <Collapsible open={open} onOpenChange={setOpen}>
      <CollapsibleTrigger asChild>
        <button
          type="button"
          disabled={count === 0}
          className={cn(
            "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs font-medium",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            count === 0
              ? "cursor-default text-muted-foreground/60"
              : "text-foreground hover:bg-accent/60",
          )}
        >
          <Icon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
          <span className="flex-1">{title}</span>
          <span className="font-mono text-[10px] tabular-nums text-muted-foreground">
            {count === 0 ? emptyLabel : formatNumber(count)}
          </span>
        </button>
      </CollapsibleTrigger>
      <CollapsibleContent animated={false}>
        <p className="px-2 pb-1 text-[10px] leading-relaxed text-muted-foreground">{hint}</p>
        {children}
      </CollapsibleContent>
    </Collapsible>
  );
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

/** Props for {@link SymbolPanel}. */
export interface SymbolPanelProps {
  repositoryId: UUID;
  /** The selected symbol's id — the `?symbol=` deep link. */
  symbolId?: UUID | null;
  /** The clicked row from the file's own symbol list, used to fill the header instantly. */
  fallback?: CodeSymbol | null;
  /** Open a symbol: move the editor to its file and line and select it. */
  onOpenSymbol: (symbol: CodeSymbol) => void;
  className?: string;
}

export function SymbolPanel({
  repositoryId,
  symbolId,
  fallback,
  onOpenSymbol,
  className,
}: SymbolPanelProps): React.JSX.Element {
  const query = useSymbol(repositoryId, symbolId ?? undefined);
  const detail = query.data;
  const symbol: CodeSymbol | null = detail ?? fallback ?? null;

  if (symbolId === null || symbolId === undefined || symbolId === "") {
    return (
      <div className={cn("flex min-h-0 min-w-0 flex-col bg-card", className)}>
        <PanelHeader title="Symbol" />
        <EmptyState
          icon={MousePointerSquareDashed}
          size="sm"
          bordered={false}
          title="No symbol selected"
          description="Click a line in the editor, or a row in the outline, to see what depends on it."
          className="my-auto"
        />
      </div>
    );
  }

  if (query.isError && symbol === null) {
    return (
      <div className={cn("flex min-h-0 min-w-0 flex-col bg-card", className)}>
        <PanelHeader title="Symbol" />
        <ErrorState
          error={query.error}
          size="sm"
          bordered={false}
          title="This symbol could not be loaded"
          onRetry={() => {
            void query.refetch();
          }}
          className="my-auto"
        />
      </div>
    );
  }

  if (symbol === null) {
    return (
      <div className={cn("flex min-h-0 min-w-0 flex-col bg-card", className)}>
        <PanelHeader title="Symbol" />
        <div className="space-y-3 p-3" aria-busy="true">
          <span className="sr-only">Loading symbol…</span>
          <Skeleton className="h-4 w-40" />
          <Skeleton className="h-3 w-28" />
          <Skeleton className="h-16 w-full rounded-md" />
          <Skeleton className="h-3 w-full" />
          <Skeleton className="h-3 w-4/5" />
          <div className="grid grid-cols-2 gap-2 pt-2">
            {[0, 1, 2, 3, 4, 5].map((position) => (
              <Skeleton key={position} className="h-9 rounded-md" />
            ))}
          </div>
        </div>
      </div>
    );
  }

  const Icon = symbolTypeIcon(symbol.type);
  const metrics = metricRows(detail?.metrics);
  const callers = detail?.callers ?? [];
  const callees = detail?.callees ?? [];
  const imports = detail?.imports ?? [];
  const tests = detail?.tests ?? [];
  const endpoints = detail?.endpoints ?? [];
  const filePath = symbol.file_path ?? null;
  const startLine = symbol.start_line === undefined || symbol.start_line === 0
    ? null
    : symbol.start_line;

  return (
    <div className={cn("flex min-h-0 min-w-0 flex-col bg-card", className)}>
      <PanelHeader title="Symbol" busy={query.isFetching} />

      <ScrollArea className="min-h-0 flex-1">
        <div className="space-y-3 p-3">
          {/* Identity ---------------------------------------------------- */}
          <div className="space-y-1.5">
            <div className="flex items-start gap-2">
              <Icon
                aria-hidden="true"
                className={cn(
                  "mt-0.5 size-4 shrink-0",
                  symbol.type === "api_endpoint" ? "text-chart-3" : "text-muted-foreground",
                )}
              />
              <h3 className="min-w-0 flex-1 break-words font-mono text-sm font-medium text-foreground">
                {symbol.name}
              </h3>
            </div>
            <p className="break-all font-mono text-[11px] text-muted-foreground">
              {symbol.qualified_name}
            </p>
            <div className="flex flex-wrap items-center gap-1.5">
              <Badge variant="outline" className="text-[10px]">
                {symbolTypeLabel(symbol.type)}
              </Badge>
              {symbol.is_async === true ? (
                <Badge variant="info" className="text-[10px]">
                  async
                </Badge>
              ) : null}
              {symbol.is_exported === true ? (
                <Badge variant="secondary" className="text-[10px]">
                  exported
                </Badge>
              ) : null}
              {symbol.is_test === true ? (
                <Badge variant="success" className="text-[10px]">
                  test
                </Badge>
              ) : null}
            </div>
            {filePath === null ? null : (
              <p className="truncate font-mono text-[11px] text-muted-foreground" title={filePath}>
                {filePath}
                {startLine === null ? "" : `:${String(startLine)}`}
              </p>
            )}
          </div>

          {/* Signature --------------------------------------------------- */}
          {symbol.signature === null || symbol.signature === undefined || symbol.signature === "" ? null : (
            <CodeSnippet
              code={symbol.signature}
              language={symbol.language}
              showLineNumbers={false}
              wrap
              maxHeight={140}
              showHeader={false}
              hideCopy={false}
            />
          )}

          {/* Return type and decorators ---------------------------------- */}
          {symbol.return_type === null ||
          symbol.return_type === undefined ||
          symbol.return_type === "" ? null : (
            <p className="text-[11px] text-muted-foreground">
              Returns <span className="font-mono text-foreground">{symbol.return_type}</span>
            </p>
          )}
          {(symbol.decorators ?? []).length === 0 ? null : (
            <div className="flex flex-wrap gap-1">
              {(symbol.decorators ?? []).map((decorator) => (
                <Badge key={decorator} variant="outline" className="font-mono text-[10px]">
                  @{decorator}
                </Badge>
              ))}
            </div>
          )}

          {/* Docstring --------------------------------------------------- */}
          {symbol.docstring === null || symbol.docstring === undefined || symbol.docstring.trim() === "" ? (
            <p className="text-[11px] italic leading-relaxed text-muted-foreground/70">
              No docstring.
            </p>
          ) : (
            <p className="whitespace-pre-wrap text-xs leading-relaxed text-muted-foreground">
              {symbol.docstring.trim()}
            </p>
          )}

          {/* Impact ------------------------------------------------------ */}
          <Button asChild size="sm" className="w-full">
            <Link
              to={impactAnalysisPath(repositoryId, {
                symbolId: symbol.id,
                qualifiedName: symbol.qualified_name,
              })}
            >
              <Radar aria-hidden="true" />
              Analyze impact
            </Link>
          </Button>

          <Separator />

          {/* Metrics ----------------------------------------------------- */}
          <section aria-label="Metrics">
            <h4 className="px-2 pb-1.5 text-xs font-medium text-foreground">Metrics</h4>
            {query.isLoading ? (
              <div className="grid grid-cols-2 gap-2">
                {[0, 1, 2, 3].map((position) => (
                  <Skeleton key={position} className="h-9 rounded-md" />
                ))}
              </div>
            ) : metrics.length === 0 ? (
              <p className="px-2 text-[11px] leading-relaxed text-muted-foreground">
                No metrics were computed for this symbol. The analyzer measures functions,
                methods and classes; declarations and re-exports have nothing to measure.
              </p>
            ) : (
              <dl className="grid grid-cols-2 gap-1.5">
                {metrics.map((row) => (
                  <SimpleTooltip key={row.label} label={row.hint}>
                    <div className="cursor-help rounded-md border border-border bg-background/40 px-2 py-1.5">
                      <dt className="truncate text-[10px] uppercase tracking-wide text-muted-foreground">
                        {row.label}
                      </dt>
                      <dd
                        className={cn(
                          "font-mono text-sm tabular-nums",
                          row.warn === true ? "text-risk-high" : "text-foreground",
                        )}
                      >
                        {row.value}
                      </dd>
                    </div>
                  </SimpleTooltip>
                ))}
              </dl>
            )}
          </section>

          <Separator />

          {/* Neighbourhood ---------------------------------------------- */}
          <div className="space-y-0.5">
            {endpoints.length === 0 ? null : (
              <Section
                title="API endpoints"
                count={endpoints.length}
                icon={Globe}
                hint="HTTP routes this symbol handles. Changing it is externally visible."
                defaultOpen
                emptyLabel="none"
              >
                <ul className="pb-1">
                  {endpoints.map((endpoint) => (
                    <EndpointRow
                      key={`${endpoint.method}-${endpoint.path}-${endpoint.file_path}`}
                      endpoint={endpoint}
                    />
                  ))}
                </ul>
              </Section>
            )}

            <Section
              title="Callers"
              count={callers.length}
              icon={ArrowUpRight}
              hint="Symbols that call this one. These are what break first if its behaviour or signature changes."
              defaultOpen
              emptyLabel="none"
            >
              <ul className="pb-1">
                {callers.map((caller) => (
                  <SymbolRow key={caller.id} symbol={caller} onOpen={onOpenSymbol} />
                ))}
              </ul>
            </Section>

            <Section
              title="Callees"
              count={callees.length}
              icon={ArrowDownRight}
              hint="Symbols this one calls. What it relies on to do its job."
              emptyLabel="none"
            >
              <ul className="pb-1">
                {callees.map((callee) => (
                  <SymbolRow key={callee.id} symbol={callee} onOpen={onOpenSymbol} />
                ))}
              </ul>
            </Section>

            <Section
              title="Imports"
              count={imports.length}
              icon={Import}
              hint="Modules and symbols brought in by the file this symbol lives in."
              emptyLabel="none"
            >
              <ul className="pb-1">
                {imports.map((imported) => (
                  <SymbolRow key={imported.id} symbol={imported} onOpen={onOpenSymbol} />
                ))}
              </ul>
            </Section>

            <Section
              title="Tests"
              count={tests.length}
              icon={FlaskConical}
              hint="Tests the analyzer linked to this symbol. Zero here is the signal behind a 'missing test' finding."
              defaultOpen
              emptyLabel="none"
            >
              <ul className="pb-1">
                {tests.map((test) => (
                  <SymbolRow key={test.id} symbol={test} onOpen={onOpenSymbol} />
                ))}
              </ul>
            </Section>
          </div>

          {query.isLoading ? null : tests.length === 0 && symbol.is_test !== true ? (
            <p className="rounded-md border border-risk-medium/30 bg-risk-medium/10 px-2.5 py-2 text-[11px] leading-relaxed text-risk-medium">
              No test covers this symbol. A change here has nothing to catch it.
            </p>
          ) : null}
        </div>
      </ScrollArea>
    </div>
  );
}

/** The pane's fixed header, so all four states share one geometry. */
function PanelHeader({ title, busy = false }: { title: string; busy?: boolean }): React.JSX.Element {
  return (
    <div className="flex h-9 shrink-0 items-center gap-2 border-b border-border px-3">
      <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
        {title}
      </span>
      {busy ? (
        <span className="ml-auto text-[10px] text-muted-foreground" role="status">
          updating…
        </span>
      ) : null}
    </div>
  );
}

export default SymbolPanel;
