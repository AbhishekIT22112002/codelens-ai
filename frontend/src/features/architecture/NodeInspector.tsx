/* eslint-disable react-refresh/only-export-components -- `impactHref` and `codeExplorerHref` are the cross-view URL contract this panel links with; other surfaces navigating to the same places should import them rather than re-spell the query parameters. */
/**
 * The side panel for whatever node is selected.
 *
 * It answers, in order: *what is this*, *how heavy is it*, *what breaks if it changes*,
 * *what does it need*, *is it tested* — and then offers the two places a reader goes next,
 * the impact view and the code explorer.
 *
 * ## Two sources, deliberately
 *
 * A `GraphNode` is cheap and always present: label, path, risk, fan-in/out, complexity, LOC.
 * A {@link import("@/types").SymbolDetail} is a second request and adds the things the graph
 * has no room for — the signature, the docstring, the full metric set, the callers and
 * callees *outside* the current slice, the endpoints it backs, and the tests that cover it.
 *
 * So the panel renders from the graph node immediately and enriches when the detail arrives.
 * Nothing on screen jumps: the graph-derived numbers stay where they are and the detail fills
 * in around them.
 *
 * ## Resolving the id
 *
 * The graph speaks node ids (`path::Qualified.name`); `/symbols/{symbol_id}` speaks UUIDs,
 * and no endpoint translates between them. So the panel looks the symbol up by name and
 * file — `GET /symbols?q=<name>&file=<path>` — and matches on the exact qualified name. Two
 * requests where one would do; the alternative is no signature and no test coverage, which
 * are two of the five things a reader came here for. If the lookup finds nothing (a renamed
 * symbol in a stale slice), the panel says so and keeps the graph-derived half.
 */

import {
  ArrowDownRight,
  ArrowUpRight,
  ExternalLink,
  FileCode2,
  FlaskConical,
  Globe,
  Layers,
  Radar,
  X,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { CopyButton } from "@/components/common/CopyButton";
import { EmptyState } from "@/components/common/EmptyState";
import { RiskBadge } from "@/components/common/RiskBadge";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { useSymbol, useSymbols } from "@/hooks/useGraph";
import { SYMBOL_TYPE_LABELS, type SymbolTypeValue } from "@/lib/constants";
import { fileName as basename, formatNumber, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { CodeSymbol, GraphNode, UUID } from "@/types";

import { FILE_NODE_API_TYPE, isFileNodeId } from "./FileNode";
import { symbolNodeId, symbolTypeIcon } from "./SymbolNode";

/* -------------------------------------------------------------------------- */
/* Cross-view links                                                           */
/* -------------------------------------------------------------------------- */

/**
 * Deep link to the impact view for one symbol.
 *
 * The contract with `ImpactPage`: `?symbol=<qualified_name>`, optionally `&file=<path>`.
 * A qualified name rather than a UUID because that is what `ImpactAnalysisRequest` accepts
 * without a lookup, and because it survives a re-index.
 */
export function impactHref(
  repositoryId: UUID,
  qualifiedName: string,
  filePath?: string,
): string {
  const params = new URLSearchParams({ symbol: qualifiedName });
  if (filePath !== undefined && filePath !== "") {
    params.set("file", filePath);
  }
  return `${repositorySectionPath(repositoryId, "impact")}?${params.toString()}`;
}

/**
 * Deep link to the code explorer.
 *
 * The contract with `CodeExplorerPage`: `?path=<file_path>`, plus `&line=<n>` to scroll to
 * and `&symbol=<qualified_name>` to select in the outline.
 */
export function codeExplorerHref(
  repositoryId: UUID,
  filePath: string,
  options: { line?: number; qualifiedName?: string } = {},
): string {
  const params = new URLSearchParams({ path: filePath });
  if (options.line !== undefined && options.line > 0) {
    params.set("line", String(options.line));
  }
  if (options.qualifiedName !== undefined && options.qualifiedName !== "") {
    params.set("symbol", options.qualifiedName);
  }
  return `${repositorySectionPath(repositoryId, "code")}?${params.toString()}`;
}

/* -------------------------------------------------------------------------- */
/* Small parts                                                                */
/* -------------------------------------------------------------------------- */

/** Rows listed per neighbour section before the rest are summarised. */
const MAX_NEIGHBOURS = 8;

/** One label/value pair in the metrics grid. */
function Metric({
  label,
  value,
  hint,
}: {
  label: string;
  value: React.ReactNode;
  hint?: string;
}): React.JSX.Element {
  const content = (
    <div className="rounded-md border border-border bg-muted/40 px-2 py-1.5">
      <div className="text-[10px] uppercase tracking-wide text-muted-foreground">{label}</div>
      <div className="text-sm font-medium tabular-nums text-foreground">{value}</div>
    </div>
  );
  return hint === undefined ? content : <SimpleTooltip label={hint}>{content}</SimpleTooltip>;
}

/** A section heading with a count. */
function SectionTitle({
  icon: Icon,
  children,
  count,
}: {
  icon: LucideIcon;
  children: React.ReactNode;
  count?: number;
}): React.JSX.Element {
  return (
    <div className="mb-1.5 flex items-center gap-1.5">
      <Icon className="size-3.5 text-muted-foreground" aria-hidden />
      <h3 className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
        {children}
      </h3>
      {count === undefined ? null : (
        <span className="text-[11px] tabular-nums text-muted-foreground">
          {formatNumber(count)}
        </span>
      )}
    </div>
  );
}

interface NeighbourRow {
  nodeId: string;
  qualifiedName: string;
  label: string;
  filePath: string;
  symbolType: string;
}

/** A clickable neighbour. */
function NeighbourButton({
  row,
  onOpen,
}: {
  row: NeighbourRow;
  onOpen?: (nodeId: string, qualifiedName: string) => void;
}): React.JSX.Element {
  const Icon = symbolTypeIcon(row.symbolType);
  return (
    <li>
      <button
        type="button"
        disabled={onOpen === undefined}
        onClick={() => {
          onOpen?.(row.nodeId, row.qualifiedName);
        }}
        title={`${row.qualifiedName}\n${row.filePath}`}
        className={cn(
          "flex w-full items-center gap-2 rounded-md px-1.5 py-1 text-left transition-colors",
          "hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
          "disabled:pointer-events-none disabled:opacity-70",
        )}
      >
        <Icon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="min-w-0 flex-1">
          <span className="block truncate font-mono text-[11px] text-foreground">{row.label}</span>
          <span className="block truncate text-[10px] text-muted-foreground">
            {truncateMiddle(row.filePath, 40)}
          </span>
        </span>
      </button>
    </li>
  );
}

/** A neighbour section, with its own empty line. */
function NeighbourList({
  rows,
  emptyLabel,
  onOpen,
}: {
  rows: readonly NeighbourRow[];
  emptyLabel: string;
  onOpen?: (nodeId: string, qualifiedName: string) => void;
}): React.JSX.Element {
  if (rows.length === 0) {
    return <p className="px-1.5 text-[11px] text-muted-foreground">{emptyLabel}</p>;
  }
  const shown = rows.slice(0, MAX_NEIGHBOURS);
  const hidden = rows.length - shown.length;
  return (
    <>
      <ul className="space-y-0.5">
        {shown.map((row) => (
          <NeighbourButton key={row.nodeId} row={row} onOpen={onOpen} />
        ))}
      </ul>
      {hidden > 0 ? (
        <p className="px-1.5 pt-1 text-[10px] text-muted-foreground">
          {`+${formatNumber(hidden)} more not listed`}
        </p>
      ) : null}
    </>
  );
}

/** Turn an API symbol into a neighbour row. */
function rowFromSymbol(symbol: CodeSymbol): NeighbourRow {
  const filePath = symbol.file_path ?? "";
  return {
    nodeId: symbolNodeId(filePath, symbol.qualified_name),
    qualifiedName: symbol.qualified_name,
    label: symbol.name,
    filePath,
    symbolType: symbol.type,
  };
}

/** Turn a graph node into a neighbour row. */
function rowFromNode(node: GraphNode): NeighbourRow {
  return {
    nodeId: node.id,
    qualifiedName: node.qualified_name,
    label: node.label === "" ? node.qualified_name : node.label,
    filePath: node.file_path,
    symbolType: String(node.type),
  };
}

/** De-duplicate rows by node id, keeping the first. */
function uniqueRows(rows: readonly NeighbourRow[]): NeighbourRow[] {
  const seen = new Set<string>();
  const result: NeighbourRow[] = [];
  for (const row of rows) {
    if (seen.has(row.nodeId)) {
      continue;
    }
    seen.add(row.nodeId);
    result.push(row);
  }
  return result;
}

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Props for {@link NodeInspector}. */
export interface NodeInspectorProps {
  repositoryId: UUID;
  /** The selected node, or `null` for the resting state. */
  node: GraphNode | null;
  /** Neighbours the current slice already knows about: what the node relies on. */
  dependencies?: readonly GraphNode[];
  /** Neighbours the current slice already knows about: what relies on the node. */
  dependents?: readonly GraphNode[];
  /**
   * Open another symbol. `nodeId` is the canonical `path::qualified_name`; the page selects
   * it when it is on the canvas and re-roots the walk when it is not.
   */
  onOpenSymbol?: (nodeId: string, qualifiedName: string) => void;
  /** Fetch one more hop around this node. */
  onExpandNode?: (nodeId: string) => void;
  onClose?: () => void;
  className?: string;
}

export function NodeInspector({
  repositoryId,
  node,
  dependencies,
  dependents,
  onOpenSymbol,
  onExpandNode,
  onClose,
  className,
}: NodeInspectorProps): React.JSX.Element {
  const isFile = node !== null && (node.type === FILE_NODE_API_TYPE || isFileNodeId(node.id));

  /* ---- Resolve the symbol UUID --------------------------------------- */

  // The bare name is what `q` ranks on; the file filter is what makes the answer unique.
  const lookupName =
    node === null ? undefined : node.label === "" ? node.qualified_name : node.label;

  const lookup = useSymbols(
    repositoryId,
    { q: lookupName, file: node?.file_path, page: 1, page_size: 50 },
    { enabled: node !== null && !isFile },
  );

  const symbolId: UUID | undefined = React.useMemo(() => {
    if (node === null) {
      return undefined;
    }
    const items = lookup.data?.items ?? [];
    const exact = items.find((item) => item.qualified_name === node.qualified_name);
    return exact?.id;
  }, [lookup.data, node]);

  const detailQuery = useSymbol(repositoryId, symbolId, { enabled: symbolId !== undefined });
  const detail = detailQuery.data;

  /* ---- Neighbour rows -------------------------------------------------- */

  const dependentRows = React.useMemo(() => {
    const fromDetail = (detail?.callers ?? []).map(rowFromSymbol);
    const fromGraph = (dependents ?? []).map(rowFromNode);
    return uniqueRows([...fromDetail, ...fromGraph]);
  }, [detail, dependents]);

  const dependencyRows = React.useMemo(() => {
    const fromDetail = [...(detail?.callees ?? []), ...(detail?.imports ?? [])].map(rowFromSymbol);
    const fromGraph = (dependencies ?? []).map(rowFromNode);
    return uniqueRows([...fromDetail, ...fromGraph]);
  }, [detail, dependencies]);

  const testRows = React.useMemo(
    () => uniqueRows((detail?.tests ?? []).map(rowFromSymbol)),
    [detail],
  );

  /* ---- Resting state -------------------------------------------------- */

  if (node === null) {
    return (
      <aside
        aria-label="Node inspector"
        className={cn(
          "flex min-h-0 flex-col rounded-lg border border-border bg-card p-4",
          className,
        )}
      >
        <EmptyState
          icon={Layers}
          size="sm"
          bordered={false}
          title="Nothing selected"
          description="Click a node to inspect its signature, metrics, dependents and tests. Double-click to fetch one more hop around it."
        />
      </aside>
    );
  }

  const metrics = detail?.metrics;
  const complexity = metrics?.cyclomatic_complexity ?? node.complexity ?? 0;
  const loc = metrics?.loc ?? node.loc ?? 0;
  const fanIn = metrics?.fan_in ?? node.fan_in ?? 0;
  const fanOut = metrics?.fan_out ?? node.fan_out ?? 0;
  const typeLabel = SYMBOL_TYPE_LABELS[node.type as SymbolTypeValue] ?? String(node.type);
  const Icon = symbolTypeIcon(String(node.type));
  const displayName = node.label === "" ? node.qualified_name : node.label;
  const isResolving = !isFile && lookup.isLoading;
  const isUnresolved = !isFile && !lookup.isLoading && symbolId === undefined;

  return (
    <aside
      aria-label={`Inspector for ${node.qualified_name}`}
      className={cn("flex min-h-0 flex-col rounded-lg border border-border bg-card", className)}
    >
      {/* Header ---------------------------------------------------------- */}
      <header className="flex items-start gap-2 border-b border-border p-3">
        <Icon className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        <div className="min-w-0 flex-1">
          <h2 className="truncate font-mono text-sm font-semibold text-foreground" title={displayName}>
            {displayName}
          </h2>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            <Badge variant="outline">{isFile ? "File" : typeLabel}</Badge>
            {isFile ? null : <RiskBadge score={node.risk ?? 0} size="sm" showScore />}
            {node.language === "" ? null : (
              <span className="text-[11px] text-muted-foreground">{node.language}</span>
            )}
          </div>
        </div>
        {onClose === undefined ? null : (
          <Button variant="ghost" size="icon" onClick={onClose} aria-label="Close the inspector">
            <X className="size-4" aria-hidden="true" />
          </Button>
        )}
      </header>

      <ScrollArea className="min-h-0 flex-1" viewportClassName="p-3">
        <div className="space-y-4">
          {/* Identity ---------------------------------------------------- */}
          <section>
            <div className="flex items-start gap-1">
              <p className="min-w-0 flex-1 break-all font-mono text-[11px] leading-relaxed text-muted-foreground">
                {node.qualified_name}
              </p>
              <CopyButton value={node.qualified_name} label="Copy the qualified name" />
            </div>
            <Link
              to={codeExplorerHref(repositoryId, node.file_path, {
                line: detail?.start_line,
                qualifiedName: node.qualified_name,
              })}
              className="mt-1 flex items-center gap-1.5 rounded text-[11px] text-primary transition-colors hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              title={node.file_path}
            >
              <FileCode2 className="size-3.5 shrink-0" aria-hidden="true" />
              <span className="truncate">{truncateMiddle(node.file_path, 44)}</span>
            </Link>
          </section>

          {/* Signature --------------------------------------------------- */}
          {isFile ? null : (
            <section>
              <SectionTitle icon={Layers}>Signature</SectionTitle>
              {isResolving ? (
                <Skeleton className="h-12 rounded-md" />
              ) : detail?.signature != null && detail.signature !== "" ? (
                <pre className="overflow-x-auto rounded-md border border-border bg-muted/40 p-2 font-mono text-[11px] leading-relaxed text-foreground">
                  <code>{detail.signature}</code>
                </pre>
              ) : (
                <p className="px-1.5 text-[11px] text-muted-foreground">
                  {isUnresolved
                    ? "This symbol is not in the latest index — the slice on screen may predate a rename."
                    : "The analyzer recorded no signature for this symbol."}
                </p>
              )}
              {detail?.docstring != null && detail.docstring !== "" ? (
                <p className="mt-1.5 line-clamp-4 text-[11px] leading-relaxed text-muted-foreground">
                  {detail.docstring}
                </p>
              ) : null}
            </section>
          )}

          {/* Metrics ----------------------------------------------------- */}
          <section>
            <SectionTitle icon={Layers}>Metrics</SectionTitle>
            {isFile ? (
              <p className="px-1.5 text-[11px] text-muted-foreground">
                A file node is a container; the metrics belong to the symbols inside it.
              </p>
            ) : (
              <div className="grid grid-cols-2 gap-1.5">
                <Metric
                  label="Complexity"
                  value={formatNumber(complexity)}
                  hint="Cyclomatic complexity: independent paths through the body."
                />
                <Metric label="Lines" value={formatNumber(loc)} hint="Lines of code in the body." />
                <Metric
                  label="Dependents"
                  value={formatNumber(fanIn)}
                  hint="Fan-in: symbols that would break if this contract changed."
                />
                <Metric
                  label="Dependencies"
                  value={formatNumber(fanOut)}
                  hint="Fan-out: symbols this one relies on."
                />
                {metrics?.cognitive_complexity === undefined ? null : (
                  <Metric
                    label="Cognitive"
                    value={formatNumber(metrics.cognitive_complexity)}
                    hint="Cognitive complexity: how hard the body is to follow, not just to branch through."
                  />
                )}
                {metrics?.maintainability_index === undefined ? null : (
                  <Metric
                    label="Maintainability"
                    value={formatNumber(metrics.maintainability_index, 0)}
                    hint="Maintainability index, 0–100. Higher is better."
                  />
                )}
              </div>
            )}
          </section>

          {/* Actions ----------------------------------------------------- */}
          <section className="space-y-1.5">
            {/* A file has no blast radius of its own — the symbols inside it do — so the
                button is absent rather than present and disabled. */}
            {isFile ? null : (
              <Button asChild className="w-full">
                <Link to={impactHref(repositoryId, node.qualified_name, node.file_path)}>
                  <Radar className="size-4" aria-hidden="true" />
                  Analyze impact
                </Link>
              </Button>
            )}
            <div className="flex gap-1.5">
              <Button asChild variant="outline" className="flex-1">
                <Link
                  to={codeExplorerHref(repositoryId, node.file_path, {
                    line: detail?.start_line,
                    qualifiedName: node.qualified_name,
                  })}
                >
                  <ExternalLink className="size-4" aria-hidden="true" />
                  Open in code
                </Link>
              </Button>
              {onExpandNode === undefined ? null : (
                <SimpleTooltip label="Fetch one more hop of neighbours around this node.">
                  <Button
                    variant="outline"
                    onClick={() => {
                      onExpandNode(node.id);
                    }}
                  >
                    Expand
                  </Button>
                </SimpleTooltip>
              )}
            </div>
          </section>

          <Separator />

          {/* Dependents -------------------------------------------------- */}
          <section>
            <SectionTitle icon={ArrowUpRight} count={dependentRows.length}>
              Dependents
            </SectionTitle>
            {isResolving && dependentRows.length === 0 ? (
              <Skeleton className="h-14 rounded-md" />
            ) : (
              <NeighbourList
                rows={dependentRows}
                emptyLabel="Nothing in the index depends on this."
                onOpen={onOpenSymbol}
              />
            )}
          </section>

          {/* Dependencies ------------------------------------------------ */}
          <section>
            <SectionTitle icon={ArrowDownRight} count={dependencyRows.length}>
              Dependencies
            </SectionTitle>
            {isResolving && dependencyRows.length === 0 ? (
              <Skeleton className="h-14 rounded-md" />
            ) : (
              <NeighbourList
                rows={dependencyRows}
                emptyLabel="This relies on nothing the analyzer could resolve."
                onOpen={onOpenSymbol}
              />
            )}
          </section>

          {/* Tests ------------------------------------------------------- */}
          {isFile ? null : (
            <section>
              <SectionTitle icon={FlaskConical} count={testRows.length}>
                Covering tests
              </SectionTitle>
              {isResolving ? (
                <Skeleton className="h-10 rounded-md" />
              ) : (
                <NeighbourList
                  rows={testRows}
                  emptyLabel="No test reaches this symbol — a change here is unguarded."
                  onOpen={onOpenSymbol}
                />
              )}
            </section>
          )}

          {/* Endpoints --------------------------------------------------- */}
          {detail?.endpoints !== undefined && detail.endpoints.length > 0 ? (
            <section>
              <SectionTitle icon={Globe} count={detail.endpoints.length}>
                HTTP routes reached
              </SectionTitle>
              <ul className="space-y-0.5">
                {detail.endpoints.map((endpoint) => (
                  <li
                    key={`${endpoint.method}-${endpoint.path}`}
                    className="flex items-center gap-1.5 px-1.5 py-0.5"
                  >
                    <Badge variant="secondary" className="font-mono text-[10px] uppercase">
                      {endpoint.method}
                    </Badge>
                    <span
                      className="min-w-0 flex-1 truncate font-mono text-[11px] text-foreground"
                      title={`${endpoint.path} · ${basename(endpoint.file_path)}`}
                    >
                      {endpoint.path}
                    </span>
                  </li>
                ))}
              </ul>
            </section>
          ) : null}

          {detailQuery.isError ? (
            <p className="text-[11px] text-destructive">
              The symbol detail could not be loaded. The graph-derived numbers above are still
              accurate.
            </p>
          ) : null}
        </div>
      </ScrollArea>
    </aside>
  );
}
NodeInspector.displayName = "NodeInspector";

export default NodeInspector;
