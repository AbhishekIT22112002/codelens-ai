/**
 * One search box, two retrieval paths.
 *
 * `GET /repositories/{id}/search` matches identifiers and paths — the thing to reach for when
 * you know what the symbol is called. `POST /repositories/{id}/semantic-search` searches embedded
 * code chunks and answers a description — the thing to reach for when you do not. They are
 * genuinely different queries and neither subsumes the other, so the mode is an explicit toggle
 * rather than a heuristic: guessing wrong here means silently running the wrong search.
 *
 * ## Degradation is admitted, never hidden
 *
 * Semantic search falls back to keyword search when the vector store is unavailable, and says so
 * by answering `mode: "keyword"` to a semantic request. That is a success, not an error — but the
 * page has to say "showing keyword matches" rather than let a keyword list pass as a semantic
 * one, or the reader will conclude the embeddings are bad when the truth is that Qdrant is down.
 * `useSearch` surfaces this as `degraded`.
 *
 * ## Typing feel
 *
 * The input is plain controlled state, so typing never waits; only the debounced term reaches a
 * query key. The previous hit list stays on screen, dimmed, while the next request is in flight,
 * so the list refines instead of flickering through an empty state on every keystroke.
 *
 * @example
 * <SearchPage repositoryId={repoId} />
 */

import { Info, Search, SearchX, Sparkles, Type } from "lucide-react";
import * as React from "react";
import { useParams } from "react-router-dom";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { SearchResults } from "@/features/search/SearchResults";
import { useSearch, type UseSearchMode } from "@/hooks/useSearch";
import { formatDuration, formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { SearchHit, SearchParams, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Options                                                                    */
/* -------------------------------------------------------------------------- */

/** Hits to request. The API caps `limit` at 100. */
const RESULT_LIMIT = 40;

/** Shortest term worth a request — one character matches most of a codebase. */
const MIN_QUERY_LENGTH = 2;

interface ModeOption {
  readonly value: UseSearchMode;
  readonly label: string;
  readonly hint: string;
  readonly icon: typeof Type;
}

const MODES: readonly ModeOption[] = [
  {
    value: "symbol",
    label: "Symbols",
    hint: "Keyword match over symbol names and file paths. Fast, exact.",
    icon: Type,
  },
  {
    value: "semantic",
    label: "Semantic",
    hint: "Embedding search over code chunks. Answers a description rather than a name.",
    icon: Sparkles,
  },
];

/** Keyword-mode narrowing. `undefined` means both symbols and files. */
interface KindOption {
  readonly value: "all" | NonNullable<SearchParams["kind"]>;
  readonly label: string;
}

const KIND_OPTIONS: readonly KindOption[] = [
  { value: "all", label: "All" },
  { value: "symbol", label: "Symbols" },
  { value: "file", label: "Files" },
];

/* -------------------------------------------------------------------------- */
/* Segmented control                                                          */
/* -------------------------------------------------------------------------- */

interface SegmentedProps<T extends string> {
  label: string;
  value: T;
  options: readonly { value: T; label: string; hint?: string }[];
  onChange: (value: T) => void;
  className?: string;
}

/**
 * A small radio group drawn as a segmented control.
 *
 * Real `<button aria-pressed>` elements rather than a Radix `Tabs`: there are no tab panels
 * here — both modes render into the same result list — and a `tablist` with no `tabpanel` is a
 * lie to a screen reader.
 */
function Segmented<T extends string>({
  label,
  value,
  options,
  onChange,
  className,
}: SegmentedProps<T>): React.JSX.Element {
  return (
    <div
      role="group"
      aria-label={label}
      className={cn(
        "inline-flex shrink-0 items-center gap-1 rounded-lg border border-border bg-muted p-1",
        className,
      )}
    >
      {options.map((option) => {
        const active = option.value === value;
        return (
          <SimpleTooltip key={option.value} label={option.hint}>
            <button
              type="button"
              aria-pressed={active}
              onClick={() => {
                onChange(option.value);
              }}
              className={cn(
                "rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
                "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                active
                  ? "bg-background text-foreground shadow-sm"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {option.label}
            </button>
          </SimpleTooltip>
        );
      })}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link SearchPage}. */
export interface SearchPageProps {
  /** Repository to search. Falls back to the `:repoId` route param when omitted. */
  repositoryId?: UUID;
  /** Term to start with, e.g. carried over from another surface. */
  initialQuery?: string;
  /** Retrieval path to start in. Default `"symbol"`. */
  initialMode?: UseSearchMode;
  /** Intercept selection instead of linking into the code explorer. */
  onSelect?: (hit: SearchHit) => void;
  className?: string;
}

export function SearchPage({
  repositoryId,
  initialQuery = "",
  initialMode = "symbol",
  onSelect,
  className,
}: SearchPageProps): React.JSX.Element {
  const params = useParams<{ repoId?: string }>();
  const resolvedRepositoryId = repositoryId ?? (params.repoId as UUID | undefined);

  const [term, setTerm] = React.useState(initialQuery);
  const [mode, setMode] = React.useState<UseSearchMode>(initialMode);
  const [kind, setKind] = React.useState<KindOption["value"]>("all");

  const search = useSearch({
    repositoryId: resolvedRepositoryId,
    query: term,
    mode,
    kind: kind === "all" ? undefined : kind,
    limit: RESULT_LIMIT,
    minLength: MIN_QUERY_LENGTH,
  });

  const showSkeletons = search.isLoading && search.results.length === 0;
  const noMatches =
    !search.isIdle &&
    !search.isError &&
    !search.isFetching &&
    !search.isDebouncing &&
    search.results.length === 0;

  return (
    <div className={cn("flex min-h-0 flex-col gap-3", className)}>
      {/* Controls ------------------------------------------------------ */}
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-[16rem] flex-1">
          <Search
            aria-hidden="true"
            className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
          />
          <label htmlFor="repository-search" className="sr-only">
            {mode === "semantic"
              ? "Describe the code you are looking for"
              : "Search symbols and file paths"}
          </label>
          <Input
            id="repository-search"
            type="search"
            value={term}
            autoComplete="off"
            spellCheck={false}
            disabled={resolvedRepositoryId === undefined}
            placeholder={
              mode === "semantic"
                ? "Describe it — “where the draft is recalculated after a voyage closes”"
                : "calculate_draft, services/draft.py, DraftController…"
            }
            onChange={(event) => {
              setTerm(event.target.value);
            }}
            className="pl-8 font-mono"
          />
        </div>

        <Segmented
          label="Retrieval mode"
          value={mode}
          options={MODES.map((option) => ({
            value: option.value,
            label: option.label,
            hint: option.hint,
          }))}
          onChange={setMode}
        />

        {mode === "symbol" ? (
          <Segmented
            label="Result kind"
            value={kind}
            options={KIND_OPTIONS}
            onChange={setKind}
          />
        ) : null}
      </div>

      {/* Meta --------------------------------------------------------- */}
      {search.isIdle ? null : (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
          <span className="tabular-nums">
            {`${formatNumber(search.total)} ${search.total === 1 ? "match" : "matches"}`}
            {search.results.length < search.total
              ? ` · showing ${formatNumber(search.results.length)}`
              : ""}
          </span>
          {search.tookMs === undefined ? null : (
            <span className="tabular-nums">{formatDuration(search.tookMs)}</span>
          )}
          {search.responseMode === undefined ? null : (
            <Badge variant="secondary" className="text-[10px] uppercase tracking-wide">
              {search.responseMode}
            </Badge>
          )}
          {search.isDebouncing || search.isPlaceholderData ? (
            <span className="italic">searching…</span>
          ) : null}
        </div>
      )}

      {search.degraded ? (
        <div
          role="status"
          className="flex items-start gap-2 rounded-md border border-risk-medium/30 bg-risk-medium/10 px-2.5 py-2"
        >
          <Info aria-hidden="true" className="mt-px size-4 shrink-0 text-risk-medium" />
          <p className="text-xs leading-relaxed text-foreground">
            <span className="font-medium">Showing keyword matches.</span> The vector store is
            unavailable, so this semantic query was answered by the keyword index instead. Results
            match on names and paths, not on meaning.
          </p>
        </div>
      ) : null}

      {/* Results ------------------------------------------------------ */}
      <div className="min-h-0 flex-1">
        {resolvedRepositoryId === undefined ? (
          <EmptyState
            icon={SearchX}
            title="No repository selected"
            description="Search is scoped to one repository's indexed commit."
          />
        ) : search.isIdle ? (
          <EmptyState
            icon={Search}
            title="Search this repository"
            description={
              mode === "semantic"
                ? "Describe what you are looking for — at least two characters. Semantic search reads the indexed code, not just the names."
                : "Type at least two characters. Symbol search matches names, qualified names and file paths."
            }
          />
        ) : search.isError ? (
          <ErrorState
            error={search.error}
            title="The search failed"
            onRetry={search.refetch}
          />
        ) : showSkeletons ? (
          <div
            className="space-y-1.5"
            role="status"
            aria-busy="true"
            aria-label="Searching"
          >
            {[0, 1, 2, 3, 4].map((index) => (
              <div key={index} className="space-y-2 rounded-lg border border-border bg-card p-2.5">
                <Skeleton className={cn("h-3.5", index % 2 === 0 ? "w-64" : "w-48")} />
                <Skeleton className="h-3 w-80 max-w-full" />
              </div>
            ))}
          </div>
        ) : noMatches ? (
          <EmptyState
            icon={SearchX}
            title={`No matches for “${search.submittedQuery}”`}
            description={
              mode === "semantic"
                ? "Try a longer description, or switch to symbol search if you know the identifier."
                : "Symbol search matches on names and paths. Switch to semantic search to describe the behaviour instead."
            }
          />
        ) : (
          <SearchResults
            hits={search.results}
            query={search.submittedQuery}
            repositoryId={resolvedRepositoryId}
            stale={search.isPlaceholderData}
            onSelect={onSelect}
          />
        )}
      </div>
    </div>
  );
}
SearchPage.displayName = "SearchPage";

export default SearchPage;
