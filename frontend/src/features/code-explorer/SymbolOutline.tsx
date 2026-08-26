/* eslint-disable react-refresh/only-export-components -- `symbolTypeIcon` is exported beside
   the outline because it is the one place the project turns a `SymbolType` into a component;
   SymbolPanel, ExplorerSearch and the impact lists all read it from here. */
/**
 * The open file's symbols, as a nested outline.
 *
 * Structure comes from `parent_symbol_id`: a method's parent is its class, a nested function's
 * parent is the function around it. Order comes from `start_line`, so the outline reads down
 * the file the way the file does. A symbol whose parent is not in this file's list (the API
 * only returns the file's own symbols) is treated as a root rather than dropped — losing a
 * method because its class lives in a base module would be worse than a flat row.
 *
 * ## Icons
 *
 * `SYMBOL_TYPE_ICONS` in `@/lib/constants` maps a `SymbolType` to a **lucide icon name**, and
 * its docstring suggests resolving that through `icons[name]`. That does not typecheck against
 * `lucide-react@0.469`: the `icons` export is a namespace object with fixed members and no
 * index signature, so an arbitrary string cannot index it. {@link symbolTypeIcon} therefore
 * resolves the same eleven names through direct imports — which is also what keeps the icon
 * set out of the bundle.
 */

import {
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
  type LucideIcon,
} from "lucide-react";
import * as React from "react";

import { ScrollArea } from "@/components/ui/scroll-area";
import { Skeleton } from "@/components/ui/skeleton";
import { SYMBOL_TYPE_LABELS, type SymbolTypeValue } from "@/lib/constants";
import { formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { CodeSymbol, UUID } from "@/types";

/* ========================================================================== */
/* Icons                                                                      */
/* ========================================================================== */

/** One component per `SymbolType`, matching the names in `SYMBOL_TYPE_ICONS`. */
const SYMBOL_TYPE_COMPONENTS: Record<SymbolTypeValue, LucideIcon> = {
  function: Braces,
  method: Parentheses,
  class: Box,
  interface: Blocks,
  variable: Variable,
  constant: Hash,
  module: Package,
  property: KeyRound,
  type_alias: Type,
  enum: ListOrdered,
  api_endpoint: Globe,
};

/**
 * The icon for a symbol type, falling back to the generic function glyph.
 *
 * Accepts a bare `string` so a `SymbolType` from a newer backend degrades instead of
 * crashing — `GraphNode.type` is deliberately `Loose<SymbolType>` for the same reason.
 */
export function symbolTypeIcon(type: string | null | undefined): LucideIcon {
  const known = (type ?? "") as SymbolTypeValue;
  return SYMBOL_TYPE_COMPONENTS[known] ?? Braces;
}

/** Human label for a symbol type, falling back to the raw value. */
export function symbolTypeLabel(type: string | null | undefined): string {
  const known = (type ?? "") as SymbolTypeValue;
  return SYMBOL_TYPE_LABELS[known] ?? (type ?? "Symbol");
}

/* ========================================================================== */
/* Outline model                                                              */
/* ========================================================================== */

interface OutlineRow {
  readonly symbol: CodeSymbol;
  readonly depth: number;
}

/**
 * Flatten the file's symbols into indented rows, parents before children.
 *
 * O(N) after one sort: a `parent -> children` bucket map, then a depth-first walk from the
 * roots. Cycles cannot happen in the data, but a `seen` set makes the walk terminate anyway
 * rather than trusting that.
 */
export function outlineRows(symbols: readonly CodeSymbol[]): OutlineRow[] {
  if (symbols.length === 0) {
    return [];
  }

  const present = new Set(symbols.map((symbol) => symbol.id));
  const childrenOf = new Map<UUID, CodeSymbol[]>();
  const roots: CodeSymbol[] = [];

  for (const symbol of symbols) {
    const parentId = symbol.parent_symbol_id;
    if (parentId === null || parentId === undefined || !present.has(parentId)) {
      roots.push(symbol);
      continue;
    }
    const bucket = childrenOf.get(parentId);
    if (bucket === undefined) {
      childrenOf.set(parentId, [symbol]);
    } else {
      bucket.push(symbol);
    }
  }

  const byLine = (left: CodeSymbol, right: CodeSymbol): number =>
    (left.start_line ?? 0) - (right.start_line ?? 0) || left.name.localeCompare(right.name);

  roots.sort(byLine);
  for (const bucket of childrenOf.values()) {
    bucket.sort(byLine);
  }

  const rows: OutlineRow[] = [];
  const seen = new Set<UUID>();

  function walk(nodes: readonly CodeSymbol[], depth: number): void {
    for (const symbol of nodes) {
      if (seen.has(symbol.id)) {
        continue;
      }
      seen.add(symbol.id);
      rows.push({ symbol, depth });
      const children = childrenOf.get(symbol.id);
      if (children !== undefined) {
        walk(children, depth + 1);
      }
    }
  }

  walk(roots, 0);
  return rows;
}

/** Whether `line` falls inside a symbol's span. Used to follow the caret. */
function containsLine(symbol: CodeSymbol, line: number): boolean {
  const start = symbol.start_line ?? 0;
  const end = symbol.end_line ?? start;
  return start > 0 && line >= start && line <= end;
}

/**
 * The innermost symbol containing `line`, or `null`.
 *
 * "Innermost" = the shortest span, so clicking inside a method selects the method rather than
 * the class around it. Exported because `CodeViewer` resolves a click the same way.
 */
export function symbolAtLine(
  symbols: readonly CodeSymbol[],
  line: number | null | undefined,
): CodeSymbol | null {
  if (line === null || line === undefined || line <= 0) {
    return null;
  }
  let best: CodeSymbol | null = null;
  let bestSpan = Number.POSITIVE_INFINITY;
  for (const symbol of symbols) {
    if (!containsLine(symbol, line)) {
      continue;
    }
    const span = (symbol.end_line ?? symbol.start_line ?? 0) - (symbol.start_line ?? 0);
    if (span < bestSpan) {
      best = symbol;
      bestSpan = span;
    }
  }
  return best;
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

/** Stable stand-in for "no symbols", so the memos below are not invalidated by identity. */
const NO_SYMBOLS: CodeSymbol[] = [];

/** Props for {@link SymbolOutline}. */
export interface SymbolOutlineProps {
  /** The open file's symbols, straight from `FileContent.symbols`. */
  symbols?: CodeSymbol[];
  /** The selected symbol, highlighted. */
  selectedSymbolId?: UUID | null;
  /** Where the caret is, so the enclosing symbol is marked without being selected. */
  activeLine?: number | null;
  /** Jump the editor to a symbol and select it. */
  onSelect: (symbol: CodeSymbol) => void;
  isLoading?: boolean;
  className?: string;
}

export function SymbolOutline({
  symbols,
  selectedSymbolId,
  activeLine,
  onSelect,
  isLoading = false,
  className,
}: SymbolOutlineProps): React.JSX.Element {
  const list = React.useMemo(() => symbols ?? NO_SYMBOLS, [symbols]);
  const rows = React.useMemo(() => outlineRows(list), [list]);
  const enclosing = React.useMemo(() => symbolAtLine(list, activeLine), [activeLine, list]);

  if (isLoading) {
    return (
      <div className={cn("space-y-1.5 p-2", className)} aria-busy="true">
        <span className="sr-only">Loading outline…</span>
        {[0, 1, 2, 3, 4, 5].map((position) => (
          <div key={position} className="flex items-center gap-2">
            <Skeleton className="size-3 rounded-sm" />
            <Skeleton className={cn("h-3", position % 2 === 0 ? "w-32" : "w-24")} />
          </div>
        ))}
      </div>
    );
  }

  if (rows.length === 0) {
    return (
      <p className={cn("px-3 py-4 text-xs leading-relaxed text-muted-foreground", className)}>
        No symbols were extracted from this file. Data files, configuration and languages the
        analyzer does not parse have no outline.
      </p>
    );
  }

  return (
    <ScrollArea className={cn("min-h-0", className)}>
      <ul className="p-1" aria-label="Symbols in this file">
        {rows.map(({ symbol, depth }) => {
          const Icon = symbolTypeIcon(symbol.type);
          const isSelected = symbol.id === selectedSymbolId;
          const isEnclosing = !isSelected && enclosing !== null && enclosing.id === symbol.id;
          return (
            <li key={symbol.id}>
              <button
                type="button"
                onClick={() => {
                  onSelect(symbol);
                }}
                aria-current={isSelected ? "true" : undefined}
                style={{ paddingLeft: 6 + depth * 12 }}
                className={cn(
                  "flex h-6 w-full items-center gap-1.5 rounded-sm pr-2 text-left text-[13px] leading-none",
                  "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring",
                  isSelected
                    ? "bg-accent text-accent-foreground"
                    : isEnclosing
                      ? "bg-accent/40 text-foreground"
                      : "text-muted-foreground hover:bg-accent/50 hover:text-foreground",
                )}
              >
                <Icon
                  aria-hidden="true"
                  className={cn(
                    "size-3.5 shrink-0",
                    symbol.type === "api_endpoint" ? "text-chart-3" : "text-muted-foreground",
                  )}
                />
                <span className="min-w-0 flex-1 truncate font-mono">{symbol.name}</span>
                {symbol.is_async === true ? (
                  <span className="shrink-0 font-mono text-[10px] uppercase text-chart-5">
                    async
                  </span>
                ) : null}
                {symbol.is_test === true ? (
                  <span className="shrink-0 font-mono text-[10px] uppercase text-chart-2">
                    test
                  </span>
                ) : null}
                <span className="shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground/70">
                  {symbol.start_line === undefined || symbol.start_line === 0
                    ? ""
                    : formatNumber(symbol.start_line)}
                </span>
              </button>
            </li>
          );
        })}
      </ul>
    </ScrollArea>
  );
}

export default SymbolOutline;
