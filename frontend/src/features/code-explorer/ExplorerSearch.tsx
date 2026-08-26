/* eslint-disable react-refresh/only-export-components -- `hitTarget` and its result type are
   exported beside the dialog because they define where a hit *lands*; the explorer page turns
   that target into the `?path=&line=&symbol=` URL, and the mapping belongs with the search that
   produced it. */
/**
 * Go to a file or a symbol, without leaving the keyboard.
 *
 * The explorer's own quick-open — `⌘P` / `Ctrl+P` — sitting *inside* the code view rather than
 * in the app palette, because the question is different: the ⌘K palette navigates the product
 * ("which pull request?"), this navigates one repository's source ("where is
 * `resolve_installation`?"). Both read the same endpoint; only the scope and the landing
 * differ, and this one always lands in the editor.
 *
 * ## Three modes over two endpoints
 *
 * | Mode       | Request                                   | Answers                          |
 * | ---------- | ----------------------------------------- | -------------------------------- |
 * | `symbol`   | `GET  …/search?kind=symbol`               | "where is this identifier?"      |
 * | `file`     | `GET  …/search?kind=file`                 | "where is this path?"            |
 * | `semantic` | `POST …/semantic-search`                  | "where is retry handled?"        |
 *
 * Semantic search **degrades to keyword search** when the vector store is unavailable and says
 * so by answering `mode: "keyword"`. `useSearch` surfaces that as `degraded`, and this dialog
 * admits it in the footer rather than presenting keyword matches as semantic ones — a
 * plausible-looking wrong answer is worse than a visible limitation (ADR-0010, ADR-0011).
 *
 * Results are already ranked by the server, so `shouldFilter={false}`: letting cmdk re-sort
 * them would throw away the ranking that cost a round trip.
 */

import { Braces, FileCode2, Sparkles, type LucideIcon } from "lucide-react";
import * as React from "react";

import {
  CommandDialog,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandLoading,
} from "@/components/ui/command";
import { Kbd } from "@/components/ui/kbd";
import { symbolTypeIcon, symbolTypeLabel } from "@/features/code-explorer/SymbolOutline";
import { useSearch, type UseSearchMode } from "@/hooks/useSearch";
import { formatDuration, formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { SearchHit, UUID } from "@/types";

/* ========================================================================== */
/* Modes                                                                      */
/* ========================================================================== */

/** Which question the box is asking. */
export type ExplorerSearchMode = "symbol" | "file" | "semantic";

interface ModeDescriptor {
  readonly key: ExplorerSearchMode;
  readonly label: string;
  readonly icon: LucideIcon;
  readonly placeholder: string;
  /** What `useSearch` is asked for. */
  readonly hookMode: UseSearchMode;
  readonly kind?: "symbol" | "file";
}

/** The default mode, named so it can also be the lookup fallback without an index access. */
const SYMBOL_MODE: ModeDescriptor = {
  key: "symbol",
  label: "Symbols",
  icon: Braces,
  placeholder: "Search functions, classes, endpoints…",
  hookMode: "symbol",
  kind: "symbol",
};

const MODES: readonly ModeDescriptor[] = [
  SYMBOL_MODE,
  {
    key: "file",
    label: "Files",
    icon: FileCode2,
    placeholder: "Search file paths…",
    hookMode: "symbol",
    kind: "file",
  },
  {
    key: "semantic",
    label: "Meaning",
    icon: Sparkles,
    placeholder: "Ask in plain language — “where is retry handled?”",
    hookMode: "semantic",
  },
];

function describeMode(mode: ExplorerSearchMode): ModeDescriptor {
  return MODES.find((entry) => entry.key === mode) ?? SYMBOL_MODE;
}

/* ========================================================================== */
/* Rows                                                                       */
/* ========================================================================== */

/** Where a hit should open. `symbolId` is only set when the hit really is a symbol. */
export interface ExplorerSearchTarget {
  path: string;
  line: number | null;
  symbolId: UUID | null;
}

/** Resolve one hit into the editor coordinates the explorer navigates to. */
export function hitTarget(hit: SearchHit): ExplorerSearchTarget {
  return {
    path: hit.file_path,
    line: hit.start_line ?? null,
    symbolId: hit.symbol_id ?? null,
  };
}

function HitRow({
  hit,
  onSelect,
}: {
  hit: SearchHit;
  onSelect: (hit: SearchHit) => void;
}): React.JSX.Element {
  const Icon = hit.kind === "file" ? FileCode2 : symbolTypeIcon(hit.symbol_type);
  const detail =
    hit.kind === "file"
      ? hit.file_path
      : `${hit.file_path}${hit.start_line === null || hit.start_line === undefined ? "" : `:${String(hit.start_line)}`}`;

  return (
    <CommandItem
      value={hit.id}
      onSelect={() => {
        onSelect(hit);
      }}
      className="items-start gap-2.5"
    >
      <Icon aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="truncate font-mono text-xs text-foreground">
          {hit.kind === "file" ? hit.file_path : (hit.qualified_name ?? hit.name)}
        </span>
        <span className="truncate font-mono text-[10px] text-muted-foreground">{detail}</span>
        {hit.snippet === null || hit.snippet === undefined || hit.snippet.trim() === "" ? null : (
          <span className="line-clamp-2 whitespace-pre-wrap break-all font-mono text-[10px] leading-relaxed text-muted-foreground/80">
            {hit.snippet.trim()}
          </span>
        )}
      </span>
      <span className="ml-auto flex shrink-0 flex-col items-end gap-0.5">
        {hit.symbol_type === null || hit.symbol_type === undefined ? null : (
          <span className="text-[10px] text-muted-foreground">
            {symbolTypeLabel(hit.symbol_type)}
          </span>
        )}
        {hit.score === undefined ? null : (
          <span className="font-mono text-[10px] tabular-nums text-muted-foreground/70">
            {hit.score.toFixed(2)}
          </span>
        )}
      </span>
    </CommandItem>
  );
}

/* ========================================================================== */
/* Component                                                                  */
/* ========================================================================== */

/** Props for {@link ExplorerSearch}. */
export interface ExplorerSearchProps {
  repositoryId: UUID;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Open a hit in the editor. The dialog closes itself first. */
  onOpen: (target: ExplorerSearchTarget) => void;
}

export function ExplorerSearch({
  repositoryId,
  open,
  onOpenChange,
  onOpen,
}: ExplorerSearchProps): React.JSX.Element {
  const [mode, setMode] = React.useState<ExplorerSearchMode>("symbol");
  const [term, setTerm] = React.useState("");
  const descriptor = describeMode(mode);

  const search = useSearch({
    repositoryId,
    query: term,
    mode: descriptor.hookMode,
    kind: descriptor.kind,
    limit: 40,
    enabled: open,
  });

  // Each visit starts fresh: a stale query from the last file the reader opened is noise.
  React.useEffect(() => {
    if (!open) {
      setTerm("");
    }
  }, [open]);

  const handleSelect = React.useCallback(
    (hit: SearchHit) => {
      onOpenChange(false);
      onOpen(hitTarget(hit));
    },
    [onOpen, onOpenChange],
  );

  const heading =
    search.total > search.results.length
      ? `${formatNumber(search.results.length)} of ${formatNumber(search.total)} matches`
      : `${formatNumber(search.results.length)} matches`;

  return (
    <CommandDialog
      open={open}
      onOpenChange={onOpenChange}
      shouldFilter={false}
      title="Find in repository"
      description="Search this repository's symbols, file paths or meaning, and open the result in the editor."
      className="sm:max-w-xl"
    >
      <CommandInput
        value={term}
        onValueChange={setTerm}
        placeholder={descriptor.placeholder}
        aria-label={descriptor.placeholder}
      />

      {/* Mode switch ------------------------------------------------------ */}
      <div
        role="tablist"
        aria-label="Search mode"
        className="flex items-center gap-1 border-b border-border px-2 py-1.5"
      >
        {MODES.map((entry) => {
          const Icon = entry.icon;
          const isActive = entry.key === mode;
          return (
            <button
              key={entry.key}
              type="button"
              role="tab"
              aria-selected={isActive}
              onClick={() => {
                setMode(entry.key);
              }}
              className={cn(
                "flex items-center gap-1.5 rounded-md px-2 py-1 text-xs font-medium transition-colors",
                "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                isActive
                  ? "bg-accent text-accent-foreground"
                  : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
              )}
            >
              <Icon aria-hidden="true" className="size-3.5" />
              {entry.label}
            </button>
          );
        })}
        <span className="ml-auto hidden items-center gap-1 text-[10px] text-muted-foreground sm:flex">
          <Kbd>↑</Kbd>
          <Kbd>↓</Kbd>
          to move
          <Kbd>↵</Kbd>
          to open
        </span>
      </div>

      <CommandList className="max-h-[22rem]">
        {search.isIdle ? (
          <CommandEmpty>
            {mode === "semantic"
              ? "Describe what you are looking for — two characters is enough to start."
              : "Type at least two characters."}
          </CommandEmpty>
        ) : search.isLoading || search.isDebouncing ? (
          <CommandLoading>Searching…</CommandLoading>
        ) : search.isError ? (
          <CommandEmpty>
            {search.error?.message ?? "The search request failed. Try again."}
          </CommandEmpty>
        ) : search.results.length === 0 ? (
          <CommandEmpty>Nothing matches “{search.submittedQuery}”.</CommandEmpty>
        ) : (
          <CommandGroup heading={heading}>
            <div className={cn(search.isPlaceholderData && "opacity-60 transition-opacity")}>
              {search.results.map((hit) => (
                <HitRow key={hit.id} hit={hit} onSelect={handleSelect} />
              ))}
            </div>
          </CommandGroup>
        )}
      </CommandList>

      {/* Footer ---------------------------------------------------------- */}
      <div className="flex items-center gap-2 border-t border-border px-3 py-1.5 text-[10px] text-muted-foreground">
        {search.degraded ? (
          <span className="text-risk-medium">
            The vector store is unavailable, so these are keyword matches, not semantic ones.
          </span>
        ) : search.responseMode === undefined ? (
          <span>Searching this repository's latest indexed commit.</span>
        ) : (
          <span>
            {search.responseMode} search
            {search.tookMs === undefined ? "" : ` · ${formatDuration(search.tookMs)}`}
          </span>
        )}
      </div>
    </CommandDialog>
  );
}

export default ExplorerSearch;
