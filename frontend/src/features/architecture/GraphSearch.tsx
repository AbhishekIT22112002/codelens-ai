/**
 * Find a symbol in the graph — or in the repository, and pull it in.
 *
 * Two answers to one question, in the order they are useful:
 *
 * 1. **On this canvas** — a substring match over the nodes already drawn. Instant, no
 *    request, and selecting one centres the viewport on it. This is the common case: the
 *    reader can see the graph and is looking for a name in it.
 * 2. **Elsewhere in this repository** — `GET /repositories/{id}/search?kind=symbol`,
 *    debounced. Selecting one *re-roots* the graph on it, because a symbol outside the
 *    current slice cannot be shown without a new walk.
 *
 * The two are never mixed: a hit that is already on the canvas is dropped from group 2, so
 * the same symbol never appears twice with two different meanings.
 *
 * ## Why a hand-written combobox
 *
 * `cmdk` is excellent inside a modal palette, where it owns focus. Here the input must stay
 * focused while a list below it moves — the popover-plus-command composition spends its
 * time fighting Radix's focus management for exactly this case. So the listbox is plain
 * markup with the ARIA combobox pattern wired up by hand: `aria-expanded`,
 * `aria-controls`, `aria-activedescendant`, `role="option"`, and Arrow / Enter / Escape /
 * Home / End. `/` focuses it from anywhere on the page, the way it does on GitHub.
 */

import { CornerDownLeft, Loader2, Search, Target, X } from "lucide-react";
import * as React from "react";

import { Input } from "@/components/ui/input";
import { Kbd } from "@/components/ui/kbd";
import { useSearch } from "@/hooks/useSearch";
import { SEARCH_DEBOUNCE_MS } from "@/lib/constants";
import { fileName as basename, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { GraphNode, UUID } from "@/types";

import { symbolTypeIcon } from "./SymbolNode";

/* -------------------------------------------------------------------------- */
/* Tuning                                                                     */
/* -------------------------------------------------------------------------- */

/** On-canvas matches listed. More than this and the list becomes its own search problem. */
const MAX_CANVAS_HITS = 8;

/** Repository matches listed. */
const MAX_REPOSITORY_HITS = 6;

/** Shortest term worth matching on. */
const MIN_TERM_LENGTH = 2;

/* -------------------------------------------------------------------------- */
/* Rows                                                                       */
/* -------------------------------------------------------------------------- */

/** What selecting a row does. */
type RowKind = "canvas" | "repository";

interface Row {
  /** DOM id, for `aria-activedescendant`. */
  domId: string;
  kind: RowKind;
  /** Node id for a canvas row; qualified name for a repository row. */
  value: string;
  label: string;
  qualifiedName: string;
  filePath: string;
  symbolType: string;
}

/**
 * Rank on-canvas matches: exact name, then prefix, then substring, then qualified-name
 * substring — the same ladder the API uses server-side, so the two lists feel like one.
 */
function scoreNode(node: GraphNode, term: string): number {
  const label = node.label.toLowerCase();
  const qualified = node.qualified_name.toLowerCase();
  if (label === term) {
    return 0;
  }
  if (label.startsWith(term)) {
    return 1;
  }
  if (label.includes(term)) {
    return 2;
  }
  if (qualified.includes(term)) {
    return 3;
  }
  return node.file_path.toLowerCase().includes(term) ? 4 : Number.POSITIVE_INFINITY;
}

/** Split a label so the matched run can be emphasised. */
function splitMatch(text: string, term: string): [string, string, string] {
  const index = text.toLowerCase().indexOf(term);
  if (index === -1) {
    return [text, "", ""];
  }
  return [text.slice(0, index), text.slice(index, index + term.length), text.slice(index + term.length)];
}

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Props for {@link GraphSearch}. */
export interface GraphSearchProps {
  repositoryId: UUID;
  /** Nodes currently in the merged response — group 1 searches these. */
  nodes: readonly GraphNode[];
  /** Select and centre a node that is already drawn. */
  onSelectNode: (nodeId: string) => void;
  /** Re-root the walk on a symbol that is not drawn. Receives a qualified name. */
  onFocusSymbol: (qualifiedName: string) => void;
  className?: string;
}

export function GraphSearch({
  repositoryId,
  nodes,
  onSelectNode,
  onFocusSymbol,
  className,
}: GraphSearchProps): React.JSX.Element {
  const [term, setTerm] = React.useState("");
  const [open, setOpen] = React.useState(false);
  const [activeIndex, setActiveIndex] = React.useState(0);
  const inputRef = React.useRef<HTMLInputElement>(null);
  const listRef = React.useRef<HTMLUListElement>(null);
  const blurTimer = React.useRef<number | undefined>(undefined);

  const normalised = term.trim().toLowerCase();
  const isSearchable = normalised.length >= MIN_TERM_LENGTH;

  /* ---- Group 1: what is on the canvas -------------------------------- */

  const canvasRows = React.useMemo((): Row[] => {
    if (!isSearchable) {
      return [];
    }
    const scored: { node: GraphNode; score: number }[] = [];
    for (const node of nodes) {
      const score = scoreNode(node, normalised);
      if (Number.isFinite(score)) {
        scored.push({ node, score });
      }
    }
    scored.sort((a, b) =>
      a.score === b.score ? a.node.label.localeCompare(b.node.label) : a.score - b.score,
    );
    return scored.slice(0, MAX_CANVAS_HITS).map(({ node }, index) => ({
      domId: `graph-search-canvas-${String(index)}`,
      kind: "canvas" as const,
      value: node.id,
      label: node.label === "" ? node.qualified_name : node.label,
      qualifiedName: node.qualified_name,
      filePath: node.file_path,
      symbolType: String(node.type),
    }));
  }, [isSearchable, nodes, normalised]);

  /* ---- Group 2: the rest of the repository --------------------------- */

  const search = useSearch({
    repositoryId,
    query: term,
    kind: "symbol",
    limit: 20,
    minLength: MIN_TERM_LENGTH,
    debounceMs: SEARCH_DEBOUNCE_MS,
    enabled: open,
  });

  const repositoryRows = React.useMemo((): Row[] => {
    if (!isSearchable) {
      return [];
    }
    const onCanvas = new Set<string>();
    for (const node of nodes) {
      onCanvas.add(node.qualified_name);
    }
    const rows: Row[] = [];
    for (const hit of search.results) {
      const qualified = hit.qualified_name ?? hit.name;
      if (qualified === "" || onCanvas.has(qualified)) {
        continue;
      }
      rows.push({
        domId: `graph-search-repo-${String(rows.length)}`,
        kind: "repository",
        value: qualified,
        label: hit.name,
        qualifiedName: qualified,
        filePath: hit.file_path,
        // No invented default: an unknown kind draws the neutral dot rather than claiming
        // to be a function.
        symbolType: hit.symbol_type ?? "",
      });
      if (rows.length >= MAX_REPOSITORY_HITS) {
        break;
      }
    }
    return rows;
  }, [isSearchable, nodes, search.results]);

  const rows = React.useMemo(() => [...canvasRows, ...repositoryRows], [canvasRows, repositoryRows]);

  // A shrinking list must never leave the active index pointing past the end.
  React.useEffect(() => {
    setActiveIndex((current) => (current >= rows.length ? 0 : current));
  }, [rows.length]);

  React.useEffect(() => {
    return () => {
      if (blurTimer.current !== undefined) {
        window.clearTimeout(blurTimer.current);
      }
    };
  }, []);

  /* ---- `/` focuses the field ----------------------------------------- */

  React.useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key !== "/" || event.metaKey || event.ctrlKey || event.altKey) {
        return;
      }
      const target = event.target;
      if (
        target instanceof HTMLInputElement ||
        target instanceof HTMLTextAreaElement ||
        (target instanceof HTMLElement && target.isContentEditable)
      ) {
        return;
      }
      event.preventDefault();
      inputRef.current?.focus();
      setOpen(true);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
    };
  }, []);

  /* ---- Selection ------------------------------------------------------ */

  const commit = React.useCallback(
    (row: Row | undefined) => {
      if (row === undefined) {
        return;
      }
      if (row.kind === "canvas") {
        onSelectNode(row.value);
      } else {
        onFocusSymbol(row.value);
      }
      setOpen(false);
      inputRef.current?.blur();
    },
    [onFocusSymbol, onSelectNode],
  );

  const handleKeyDown = React.useCallback(
    (event: React.KeyboardEvent<HTMLInputElement>) => {
      if (event.key === "Escape") {
        if (open) {
          setOpen(false);
        } else {
          setTerm("");
        }
        return;
      }
      if (event.key === "Enter") {
        event.preventDefault();
        commit(rows[activeIndex]);
        return;
      }
      if (rows.length === 0) {
        return;
      }
      if (event.key === "ArrowDown") {
        event.preventDefault();
        setOpen(true);
        setActiveIndex((current) => (current + 1) % rows.length);
        return;
      }
      if (event.key === "ArrowUp") {
        event.preventDefault();
        setOpen(true);
        setActiveIndex((current) => (current - 1 + rows.length) % rows.length);
        return;
      }
      if (event.key === "Home") {
        event.preventDefault();
        setActiveIndex(0);
        return;
      }
      if (event.key === "End") {
        event.preventDefault();
        setActiveIndex(rows.length - 1);
      }
    },
    [activeIndex, commit, open, rows],
  );

  // Keep the active row in view when the arrows walk past the edge of the box.
  React.useEffect(() => {
    const list = listRef.current;
    if (list === null || !open) {
      return;
    }
    const active = list.querySelector<HTMLElement>('[data-active="true"]');
    active?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, open]);

  const showList = open && isSearchable;
  const activeRow = rows[activeIndex];

  return (
    <div className={cn("relative", className)}>
      <div className="relative">
        <Search
          aria-hidden="true"
          className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
        />
        <Input
          ref={inputRef}
          type="search"
          role="combobox"
          value={term}
          placeholder="Find a symbol in the graph…"
          aria-label="Find a symbol in the graph"
          aria-expanded={showList}
          aria-controls="graph-search-listbox"
          aria-autocomplete="list"
          aria-activedescendant={showList && activeRow !== undefined ? activeRow.domId : undefined}
          autoComplete="off"
          spellCheck={false}
          className="h-9 pl-8 pr-16 font-mono text-xs"
          onChange={(event) => {
            setTerm(event.target.value);
            setActiveIndex(0);
            setOpen(true);
          }}
          onFocus={() => {
            setOpen(true);
          }}
          onBlur={() => {
            // Deferred so a click on a row lands before the list unmounts.
            blurTimer.current = window.setTimeout(() => {
              setOpen(false);
            }, 120);
          }}
          onKeyDown={handleKeyDown}
        />
        <div className="absolute right-2 top-1/2 flex -translate-y-1/2 items-center gap-1">
          {search.isFetching || search.isDebouncing ? (
            <Loader2 className="size-3.5 animate-spin text-muted-foreground" aria-hidden="true" />
          ) : null}
          {term === "" ? (
            <Kbd className="hidden sm:inline-flex">/</Kbd>
          ) : (
            <button
              type="button"
              aria-label="Clear the search"
              onClick={() => {
                setTerm("");
                setOpen(false);
                inputRef.current?.focus();
              }}
              className="rounded p-0.5 text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <X className="size-3.5" aria-hidden="true" />
            </button>
          )}
        </div>
      </div>

      {showList ? (
        <div className="absolute left-0 right-0 top-full z-20 mt-1 overflow-hidden rounded-lg border border-border bg-popover shadow-panel">
          <ul
            id="graph-search-listbox"
            ref={listRef}
            role="listbox"
            aria-label="Symbol matches"
            className="max-h-72 overflow-y-auto p-1"
          >
            {rows.length === 0 ? (
              <li
                role="option"
                aria-selected={false}
                aria-disabled="true"
                className="px-2 py-6 text-center text-xs text-muted-foreground"
              >
                {search.isFetching || search.isDebouncing
                  ? "Searching…"
                  : `No symbol matches “${term.trim()}”.`}
              </li>
            ) : null}

            {canvasRows.length > 0 ? (
              <li
                aria-hidden="true"
                className="px-2 pb-1 pt-1.5 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground"
              >
                On this canvas
              </li>
            ) : null}
            {canvasRows.map((row, index) => (
              <SearchRow
                key={row.domId}
                row={row}
                term={normalised}
                active={index === activeIndex}
                onCommit={commit}
                onHover={setActiveIndex}
                index={index}
              />
            ))}

            {repositoryRows.length > 0 ? (
              <li
                aria-hidden="true"
                className="px-2 pb-1 pt-2 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground"
              >
                Elsewhere in this repository · walks from there
              </li>
            ) : null}
            {repositoryRows.map((row, index) => (
              <SearchRow
                key={row.domId}
                row={row}
                term={normalised}
                active={canvasRows.length + index === activeIndex}
                onCommit={commit}
                onHover={setActiveIndex}
                index={canvasRows.length + index}
              />
            ))}
          </ul>

          {search.isError ? (
            <p className="border-t border-border px-2.5 py-1.5 text-[11px] text-destructive">
              The repository search failed; only the canvas was searched.
            </p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
GraphSearch.displayName = "GraphSearch";

/* -------------------------------------------------------------------------- */
/* One row                                                                    */
/* -------------------------------------------------------------------------- */

interface SearchRowProps {
  row: Row;
  term: string;
  active: boolean;
  index: number;
  onCommit: (row: Row) => void;
  onHover: (index: number) => void;
}

const SearchRow = React.memo(function SearchRow({
  row,
  term,
  active,
  index,
  onCommit,
  onHover,
}: SearchRowProps): React.JSX.Element {
  const Icon = symbolTypeIcon(row.symbolType);
  const [before, match, after] = splitMatch(row.label, term);

  return (
    <li
      id={row.domId}
      role="option"
      aria-selected={active}
      data-active={active ? "true" : undefined}
      // `onMouseDown` rather than `onClick`: the input's blur fires first otherwise.
      onMouseDown={(event) => {
        event.preventDefault();
        onCommit(row);
      }}
      onMouseEnter={() => {
        onHover(index);
      }}
      className={cn(
        "flex cursor-pointer items-center gap-2 rounded-md px-2 py-1.5",
        active ? "bg-accent text-accent-foreground" : "text-foreground",
      )}
    >
      <Icon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
      <span className="min-w-0 flex-1">
        <span className="block truncate font-mono text-xs">
          {before}
          <mark className="bg-transparent font-semibold text-primary">{match}</mark>
          {after}
        </span>
        <span className="block truncate text-[10px] text-muted-foreground">
          {truncateMiddle(row.qualifiedName, 44)}
          {row.filePath === "" ? "" : ` · ${basename(row.filePath)}`}
        </span>
      </span>
      {row.kind === "repository" ? (
        <Target className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
      ) : null}
      {active ? (
        <CornerDownLeft className="size-3 shrink-0 text-muted-foreground" aria-hidden="true" />
      ) : null}
    </li>
  );
});

export default GraphSearch;
