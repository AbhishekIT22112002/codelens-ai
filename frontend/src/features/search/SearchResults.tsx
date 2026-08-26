/* eslint-disable react-refresh/only-export-components -- `highlightTerms` is exported beside the list because the emphasis rule is part of what a result row *is*, and the search page reuses it in its own summary line. */
/**
 * Ranked search hits, in the server's order.
 *
 * ## The order is the server's
 *
 * Both retrieval paths rank: keyword search scores name and path matches in SQL, semantic search
 * returns cosine-ordered chunks. Nothing here re-sorts or re-filters — a client that reordered a
 * scored list would be silently overriding the retrieval it just asked for. The `score` is shown
 * instead, so the reader can see how steeply relevance falls off and judge where to stop.
 *
 * ## Three kinds of hit, three destinations
 *
 * `kind` decides what the row *is* and where it goes: a `symbol` hit deep-links to its line and
 * selects the symbol in the explorer, a `file` hit opens the file, and a `chunk` hit — which only
 * ever comes back from semantic search — opens at the start of the matched span. All three use
 * the shared `codeExplorerPath` contract, so the explorer needs to know nothing about search.
 */

import {
  Blocks,
  Box,
  Braces,
  FileCode2,
  Globe,
  Hash,
  KeyRound,
  ListOrdered,
  Package,
  Parentheses,
  Quote,
  Type,
  Variable,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { codeExplorerPath } from "@/components/layout/CommandPalette";
import { LanguageDot } from "@/components/common/LanguageDot";
import { Badge } from "@/components/ui/badge";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { SYMBOL_TYPE_LABELS, type SymbolTypeValue } from "@/lib/constants";
import { formatPercent, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { SearchHit, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Icons                                                                      */
/* -------------------------------------------------------------------------- */

/**
 * Icon per symbol type.
 *
 * `SYMBOL_TYPE_ICONS` in `lib/constants` holds the *names* of these icons, to be resolved
 * through lucide's `icons` registry — which this pinned build of `lucide-react` does not export.
 * So the components are imported directly and mapped here, with the same choices, rather than
 * looked up by string.
 */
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

function iconFor(hit: SearchHit): LucideIcon {
  if (hit.kind === "file") {
    return FileCode2;
  }
  if (hit.kind === "chunk") {
    return Quote;
  }
  const type = hit.symbol_type;
  if (type != null && type in SYMBOL_TYPE_COMPONENTS) {
    return SYMBOL_TYPE_COMPONENTS[type];
  }
  return Braces;
}

/** Human label for the badge: the symbol type, or the hit kind when there is none. */
function kindLabel(hit: SearchHit): string {
  const type = hit.symbol_type;
  if (type != null && type in SYMBOL_TYPE_LABELS) {
    return SYMBOL_TYPE_LABELS[type];
  }
  return hit.kind === "chunk" ? "Code chunk" : hit.kind === "file" ? "File" : "Symbol";
}

/* -------------------------------------------------------------------------- */
/* Emphasis                                                                   */
/* -------------------------------------------------------------------------- */

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/**
 * Wrap every occurrence of `terms` in `text` with a `<mark>`.
 *
 * Terms come from the hit's own `highlights` when the server supplied them — those are the
 * fragments it actually matched — and fall back to the words of the query otherwise. Single
 * characters are dropped: marking every `a` in a file of code is noise, not emphasis.
 *
 * @param text The text to emphasise within.
 * @param terms Fragments to mark, case-insensitively.
 * @param keyPrefix Prefix for the generated React keys.
 */
export function highlightTerms(
  text: string,
  terms: readonly string[],
  keyPrefix: string,
): React.ReactNode {
  const needles = [...new Set(terms.map((term) => term.trim()).filter((term) => term.length > 1))];
  if (needles.length === 0 || text === "") {
    return text;
  }

  // One capture group, so `split` puts the matches at the odd indices.
  const pattern = new RegExp(`(${needles.map(escapeRegExp).join("|")})`, "gi");
  const segments = text.split(pattern);
  if (segments.length === 1) {
    return text;
  }

  return segments.map((segment, index) =>
    index % 2 === 1 ? (
      <mark
        key={`${keyPrefix}-m${String(index)}`}
        className="rounded-sm bg-primary/20 px-0.5 text-foreground"
      >
        {segment}
      </mark>
    ) : (
      segment
    ),
  );
}

/** The fragments to emphasise for one hit. */
function termsFor(hit: SearchHit, query: string): string[] {
  const highlights = hit.highlights ?? [];
  if (highlights.length > 0) {
    return highlights;
  }
  return query.split(/\s+/).filter((word) => word !== "");
}

/* -------------------------------------------------------------------------- */
/* Location                                                                   */
/* -------------------------------------------------------------------------- */

/** `src/services/draft.py:42–87`, degrading to the bare path when there are no lines. */
function locationLabel(hit: SearchHit): string {
  const start = hit.start_line;
  const end = hit.end_line;
  if (typeof start !== "number" || start <= 0) {
    return hit.file_path;
  }
  if (typeof end !== "number" || end <= start) {
    return `${hit.file_path}:${String(start)}`;
  }
  return `${hit.file_path}:${String(start)}–${String(end)}`;
}

function hrefFor(hit: SearchHit, repositoryId: UUID): string {
  return codeExplorerPath(repositoryId, {
    path: hit.file_path,
    line: hit.kind === "file" ? null : hit.start_line,
    symbolId: hit.symbol_id,
  });
}

/* -------------------------------------------------------------------------- */
/* Row                                                                        */
/* -------------------------------------------------------------------------- */

interface ResultRowProps {
  hit: SearchHit;
  query: string;
  repositoryId?: UUID;
  onSelect?: (hit: SearchHit) => void;
  rowKey: string;
}

function ResultRow({
  hit,
  query,
  repositoryId,
  onSelect,
  rowKey,
}: ResultRowProps): React.JSX.Element {
  const Icon = iconFor(hit);
  const terms = termsFor(hit, query);
  const location = locationLabel(hit);
  const snippet = hit.snippet ?? "";
  const hasScore = typeof hit.score === "number" && hit.score > 0;

  const body = (
    <>
      <span className="flex min-w-0 items-start gap-2">
        <Icon aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-muted-foreground" />

        <span className="min-w-0 flex-1 space-y-1">
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <span className="truncate font-mono text-sm font-medium text-foreground">
              {highlightTerms(hit.name, terms, `${rowKey}-name`)}
            </span>
            <Badge variant="outline" className="shrink-0 text-[10px]">
              {kindLabel(hit)}
            </Badge>
            {hit.language == null ? null : (
              <LanguageDot language={hit.language} size="sm" />
            )}
          </span>

          {hit.qualified_name == null ||
          hit.qualified_name === "" ||
          hit.qualified_name === hit.name ? null : (
            <span
              title={hit.qualified_name}
              className="block truncate font-mono text-[11px] text-muted-foreground"
            >
              {highlightTerms(
                truncateMiddle(hit.qualified_name, 96),
                terms,
                `${rowKey}-qualified`,
              )}
            </span>
          )}

          <span title={hit.file_path} className="block truncate font-mono text-xs text-primary/90">
            {truncateMiddle(location, 96)}
          </span>

          {snippet.trim() === "" ? null : (
            <span className="mt-1 block overflow-x-auto rounded-md border border-border bg-muted/30 px-2 py-1">
              <code className="block whitespace-pre font-mono text-[11px] leading-relaxed text-foreground/90">
                {highlightTerms(snippet.replace(/\s+$/, ""), terms, `${rowKey}-snippet`)}
              </code>
            </span>
          )}
        </span>
      </span>

      {hasScore ? (
        <span className="ml-2 flex shrink-0 flex-col items-end gap-1">
          <SimpleTooltip label="Retrieval score for this hit">
            <span className="cursor-help font-mono text-[11px] tabular-nums text-muted-foreground">
              {formatPercent(hit.score, 0)}
            </span>
          </SimpleTooltip>
          <span aria-hidden="true" className="h-1 w-12 overflow-hidden rounded-full bg-muted">
            <span
              className="block h-full rounded-full bg-primary/70"
              style={{ width: `${String(Math.min(100, Math.max(2, (hit.score ?? 0) * 100)))}%` }}
            />
          </span>
        </span>
      ) : null}
    </>
  );

  const shell =
    "flex w-full items-start justify-between gap-2 rounded-lg border border-border bg-card p-2.5 text-left transition-colors hover:border-primary/40 hover:bg-accent/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background";

  if (onSelect !== undefined) {
    return (
      <button
        type="button"
        className={shell}
        onClick={() => {
          onSelect(hit);
        }}
      >
        {body}
      </button>
    );
  }

  if (repositoryId === undefined) {
    // No repository, no explorer to link into: still render the hit rather than dropping it.
    return <div className={cn(shell, "hover:border-border hover:bg-card")}>{body}</div>;
  }

  return (
    <Link to={hrefFor(hit, repositoryId)} className={shell}>
      {body}
    </Link>
  );
}

/* -------------------------------------------------------------------------- */
/* List                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link SearchResults}. */
export interface SearchResultsProps {
  /** Hits in the server's ranked order. */
  hits: readonly SearchHit[];
  /** The term these hits correspond to — the debounced one, not the raw input. */
  query: string;
  /** Owning repository; rows link into its code explorer when present. */
  repositoryId?: UUID;
  /** Dim the list because a fresher request is in flight. */
  stale?: boolean;
  /** Intercept selection instead of navigating — for a host that owns its own routing. */
  onSelect?: (hit: SearchHit) => void;
  className?: string;
}

export function SearchResults({
  hits,
  query,
  repositoryId,
  stale = false,
  onSelect,
  className,
}: SearchResultsProps): React.JSX.Element {
  return (
    <ul
      className={cn("space-y-1.5 transition-opacity", stale && "opacity-60", className)}
      aria-busy={stale || undefined}
    >
      {hits.map((hit, index) => {
        const rowKey = `${hit.kind}-${hit.id}-${String(index)}`;
        return (
          <li key={rowKey}>
            <ResultRow
              hit={hit}
              query={query}
              repositoryId={repositoryId}
              onSelect={onSelect}
              rowKey={rowKey}
            />
          </li>
        );
      })}
    </ul>
  );
}
SearchResults.displayName = "SearchResults";

export default SearchResults;
