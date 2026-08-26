/* eslint-disable react-refresh/only-export-components -- the URL codec lives beside the form
   on purpose: this module defines what an impact question *is*, and every surface that links
   into the page (`SymbolPanel`, the architecture inspector, a finding) builds its href with
   `impactAnalysisPath`. Splitting the two would give two places to agree about `?depth=`. */
/**
 * Ask the question: *what breaks if I change this?*
 *
 * Three inputs, in the order they matter.
 *
 * 1. **The root.** A searchable combobox over `GET /repositories/{id}/symbols`, which filters
 *    case-insensitively across name and qualified name server-side, so the list is ranked by
 *    the index rather than by whatever happens to be in memory. The API needs `symbol_id` or
 *    `qualified_name` and answers 422 without one, so the Analyze button stays disabled until
 *    a root exists.
 * 2. **Depth.** `1..10` hops (the API's own range, default 5). A native range input, because
 *    no slider primitive exists in `components/ui` and adding one would be a dependency.
 * 3. **Relationship types.** Which edges the walk is allowed to follow. Omitting the filter
 *    entirely is *not* the same as ticking everything: the server's default excludes
 *    `defines`, which is containment rather than dependency — following it backwards would
 *    report a symbol's own module as one of its dependents and inflate the blast radius. So
 *    the checkboxes cover {@link IMPACT_RELATIONSHIP_TYPES} and `null` means "the default".
 *
 * ## The URL is the state
 *
 * A blast radius is a pure read (see `hooks/useImpact.ts`), and "look at what this touches" is
 * something a reviewer pastes into a pull request. So the committed question lives in the
 * query string — `?symbol=&qn=&depth=&types=` — and this module owns the codec for it:
 * {@link readImpactValue} parses, {@link impactSearchParams} serialises,
 * {@link impactAnalysisPath} builds a link.
 */

import { ChevronsUpDown, Radar, RotateCcw, Search } from "lucide-react";
import * as React from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
  CommandLoading,
} from "@/components/ui/command";
import { Label } from "@/components/ui/label";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { symbolTypeIcon, symbolTypeLabel } from "@/features/code-explorer/SymbolOutline";
import { useDebounce } from "@/hooks/useDebounce";
import { useSymbols } from "@/hooks/useGraph";
import { RELATIONSHIP_COLORS, RELATIONSHIP_TYPES } from "@/lib/constants";
import { fileName, formatNumber, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { CodeSymbol, RelationshipType, UUID } from "@/types";

/* ========================================================================== */
/* Contract                                                                   */
/* ========================================================================== */

/** Query-parameter names. One place, so the codec and every link agree. */
export const IMPACT_PARAMS = {
  symbol: "symbol",
  qualifiedName: "qn",
  depth: "depth",
  types: "types",
} as const;

/** The API's default traversal depth (`ImpactAnalysisRequest.max_depth`). */
export const DEFAULT_IMPACT_DEPTH = 5;

/** The API's accepted depth range. */
export const IMPACT_DEPTH_RANGE = { min: 1, max: 10 } as const;

/**
 * Relationship types the traversal may follow.
 *
 * Every type except `defines`, mirroring `IMPACT_EDGE_TYPES` in
 * `app/services/analysis/impact.py`: `defines` is containment, so following it backwards
 * would count a symbol's own declaring module as a dependent.
 */
export const IMPACT_RELATIONSHIP_TYPES: readonly RelationshipType[] = RELATIONSHIP_TYPES.filter(
  (type) => type !== "defines",
);

/**
 * The impact question, as the form holds it.
 *
 * `relationshipTypes` is `null` for "the server's default set", which is deliberately not the
 * same as every box ticked. `label` is display-only and never serialised: after a reload it is
 * recovered from `qualifiedName`, or from the result's `root.label`.
 */
export interface ImpactFormValue {
  symbolId: UUID | null;
  qualifiedName: string | null;
  maxDepth: number;
  relationshipTypes: RelationshipType[] | null;
  label: string | null;
}

/** An empty question — no root chosen yet. */
export const EMPTY_IMPACT_VALUE: ImpactFormValue = {
  symbolId: null,
  qualifiedName: null,
  maxDepth: DEFAULT_IMPACT_DEPTH,
  relationshipTypes: null,
  label: null,
};

/** Whether the API would accept this question (it needs a root, or it answers 422). */
export function hasRoot(value: ImpactFormValue): boolean {
  return (
    (value.symbolId !== null && value.symbolId !== "") ||
    (value.qualifiedName !== null && value.qualifiedName.trim() !== "")
  );
}

function clampDepth(raw: string | number | null): number {
  const parsed = typeof raw === "number" ? raw : Number.parseInt(raw ?? "", 10);
  if (!Number.isFinite(parsed)) {
    return DEFAULT_IMPACT_DEPTH;
  }
  return Math.min(IMPACT_DEPTH_RANGE.max, Math.max(IMPACT_DEPTH_RANGE.min, Math.trunc(parsed)));
}

function parseTypes(raw: string | null): RelationshipType[] | null {
  if (raw === null || raw.trim() === "") {
    return null;
  }
  const known = new Set<string>(IMPACT_RELATIONSHIP_TYPES);
  const parsed = raw
    .split(",")
    .map((part) => part.trim())
    .filter((part) => known.has(part)) as RelationshipType[];
  // An all-unknown list is a typo, not a filter: fall back to the server default rather than
  // sending an empty array, which would find nothing at all.
  return parsed.length === 0 ? null : parsed;
}

/** Parse the committed question out of a `URLSearchParams`. */
export function readImpactValue(params: URLSearchParams): ImpactFormValue {
  const symbolId = params.get(IMPACT_PARAMS.symbol);
  const qualifiedName = params.get(IMPACT_PARAMS.qualifiedName);
  return {
    symbolId: symbolId === null || symbolId === "" ? null : symbolId,
    qualifiedName: qualifiedName === null || qualifiedName === "" ? null : qualifiedName,
    maxDepth: clampDepth(params.get(IMPACT_PARAMS.depth)),
    relationshipTypes: parseTypes(params.get(IMPACT_PARAMS.types)),
    label: qualifiedName === null || qualifiedName === "" ? null : qualifiedName,
  };
}

/** Serialise a question back into query parameters, omitting everything at its default. */
export function impactSearchParams(value: ImpactFormValue): URLSearchParams {
  const params = new URLSearchParams();
  if (value.symbolId !== null && value.symbolId !== "") {
    params.set(IMPACT_PARAMS.symbol, value.symbolId);
  }
  if (value.qualifiedName !== null && value.qualifiedName.trim() !== "") {
    params.set(IMPACT_PARAMS.qualifiedName, value.qualifiedName.trim());
  }
  if (value.maxDepth !== DEFAULT_IMPACT_DEPTH) {
    params.set(IMPACT_PARAMS.depth, String(clampDepth(value.maxDepth)));
  }
  if (value.relationshipTypes !== null && value.relationshipTypes.length > 0) {
    params.set(IMPACT_PARAMS.types, value.relationshipTypes.join(","));
  }
  return params;
}

/** What a link into the impact page may prefill. */
export interface ImpactLinkOptions {
  symbolId?: UUID | null;
  qualifiedName?: string | null;
  maxDepth?: number;
  relationshipTypes?: RelationshipType[] | null;
}

/**
 * Build a link to the impact page, prefilled.
 *
 * The shared contract for every "Analyze impact" affordance in the app.
 *
 * @example
 * <Link to={impactAnalysisPath(repoId, { symbolId: symbol.id, qualifiedName: symbol.qualified_name })}>
 */
export function impactAnalysisPath(
  repositoryId: UUID,
  options: ImpactLinkOptions = {},
): string {
  const params = impactSearchParams({
    symbolId: options.symbolId ?? null,
    qualifiedName: options.qualifiedName ?? null,
    maxDepth: options.maxDepth ?? DEFAULT_IMPACT_DEPTH,
    relationshipTypes: options.relationshipTypes ?? null,
    label: null,
  });
  const query = params.toString();
  const base = repositorySectionPath(repositoryId, "impact");
  return query === "" ? base : `${base}?${query}`;
}

/* ========================================================================== */
/* Symbol picker                                                              */
/* ========================================================================== */

/** Candidate pool the server ranks the page out of. The API caps this at 200. */
const SYMBOL_CANDIDATE_POOL = 100;

/** Rows shown in the combobox at once. */
const SYMBOL_PAGE_SIZE = 30;

function SymbolPicker({
  repositoryId,
  value,
  onPick,
}: {
  repositoryId: UUID;
  value: ImpactFormValue;
  onPick: (symbol: CodeSymbol) => void;
}): React.JSX.Element {
  const [open, setOpen] = React.useState(false);
  const [term, setTerm] = React.useState("");
  const debouncedTerm = useDebounce(term).trim();

  const query = useSymbols(
    repositoryId,
    {
      q: debouncedTerm === "" ? undefined : debouncedTerm,
      page: 1,
      page_size: SYMBOL_PAGE_SIZE,
      limit: SYMBOL_CANDIDATE_POOL,
    },
    // The pool is only worth fetching while the list is on screen.
    { enabled: open },
  );

  const items = query.data?.items ?? [];
  const total = query.data?.total ?? items.length;
  const selectedLabel = value.label ?? value.qualifiedName;

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          role="combobox"
          aria-expanded={open}
          aria-label="Choose the symbol to analyse"
          className="w-full justify-between font-normal"
        >
          <span
            className={cn(
              "min-w-0 truncate font-mono text-xs",
              selectedLabel === null && "text-muted-foreground",
            )}
          >
            {selectedLabel === null ? "Choose a symbol…" : truncateMiddle(selectedLabel, 52)}
          </span>
          <ChevronsUpDown aria-hidden="true" className="opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="start" className="w-[min(28rem,90vw)] p-0">
        {/* The server already ranked these, so cmdk must not reorder them. */}
        <Command shouldFilter={false} loop>
          <CommandInput
            value={term}
            onValueChange={setTerm}
            placeholder="Search functions, classes, endpoints…"
          />
          <CommandList>
            {query.isLoading ? (
              <CommandLoading>Searching the symbol index…</CommandLoading>
            ) : query.isError ? (
              <CommandEmpty>The symbol index could not be searched.</CommandEmpty>
            ) : items.length === 0 ? (
              <CommandEmpty>
                {debouncedTerm === ""
                  ? "This repository has no indexed symbols yet."
                  : `Nothing matches “${debouncedTerm}”.`}
              </CommandEmpty>
            ) : (
              <CommandGroup
                heading={
                  total > items.length
                    ? `${formatNumber(items.length)} of ${formatNumber(total)} matches`
                    : `${formatNumber(items.length)} matches`
                }
              >
                {items.map((symbol) => {
                  const Icon = symbolTypeIcon(symbol.type);
                  return (
                    <CommandItem
                      key={symbol.id}
                      value={symbol.id}
                      onSelect={() => {
                        onPick(symbol);
                        setOpen(false);
                      }}
                    >
                      <Icon aria-hidden="true" className="size-3.5" />
                      <span className="flex min-w-0 flex-1 flex-col">
                        <span className="truncate font-mono text-xs text-foreground">
                          {symbol.qualified_name}
                        </span>
                        <span className="truncate font-mono text-[10px] text-muted-foreground">
                          {symbol.file_path === null || symbol.file_path === undefined
                            ? symbolTypeLabel(symbol.type)
                            : `${fileName(symbol.file_path)}${
                                symbol.start_line === undefined || symbol.start_line === 0
                                  ? ""
                                  : `:${String(symbol.start_line)}`
                              }`}
                        </span>
                      </span>
                      <Badge variant="outline" className="shrink-0 text-[10px]">
                        {symbolTypeLabel(symbol.type)}
                      </Badge>
                    </CommandItem>
                  );
                })}
              </CommandGroup>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

/* ========================================================================== */
/* Form                                                                      */
/* ========================================================================== */

/** Props for {@link ImpactForm}. */
export interface ImpactFormProps {
  repositoryId: UUID;
  /** The current draft. */
  value: ImpactFormValue;
  /**
   * The draft changed.
   *
   * `committed` is `true` for changes that should take effect immediately — depth and the
   * relationship filter, which only refine a question that already has a root. Picking a new
   * root reports `false`, because that is a new question and deserves a deliberate Analyze.
   */
  onChange: (value: ImpactFormValue, committed: boolean) => void;
  /** Run the analysis with the current draft. */
  onSubmit: () => void;
  /** Reset to an empty question. */
  onReset?: () => void;
  isRunning?: boolean;
  /** `true` when the draft differs from what is on screen. */
  isDirty?: boolean;
  className?: string;
}

export function ImpactForm({
  repositoryId,
  value,
  onChange,
  onSubmit,
  onReset,
  isRunning = false,
  isDirty = false,
  className,
}: ImpactFormProps): React.JSX.Element {
  const rootChosen = hasRoot(value);
  const activeTypes = value.relationshipTypes;

  const toggleType = (type: RelationshipType, checked: boolean): void => {
    const current = activeTypes ?? [...IMPACT_RELATIONSHIP_TYPES];
    const next = checked ? [...current, type] : current.filter((entry) => entry !== type);
    const isEverything =
      next.length === IMPACT_RELATIONSHIP_TYPES.length &&
      IMPACT_RELATIONSHIP_TYPES.every((entry) => next.includes(entry));
    // "Everything" and "no filter" mean the same walk; send the shorter one so the URL and the
    // cache key stay tidy. An empty selection also means the default, because a walk that may
    // follow no edges would always answer "nothing".
    onChange(
      { ...value, relationshipTypes: isEverything || next.length === 0 ? null : next },
      rootChosen,
    );
  };

  return (
    <form
      className={cn("space-y-4", className)}
      onSubmit={(event) => {
        event.preventDefault();
        onSubmit();
      }}
    >
      {/* Root ------------------------------------------------------------ */}
      <div className="space-y-1.5">
        <Label htmlFor="impact-symbol">Symbol</Label>
        <div id="impact-symbol">
          <SymbolPicker
            repositoryId={repositoryId}
            value={value}
            onPick={(symbol) => {
              onChange(
                {
                  ...value,
                  symbolId: symbol.id,
                  qualifiedName: symbol.qualified_name,
                  label: symbol.qualified_name,
                },
                false,
              );
            }}
          />
        </div>
        <p className="text-[11px] leading-relaxed text-muted-foreground">
          The change you are considering. Everything below is measured outward from here.
        </p>
      </div>

      {/* Depth ----------------------------------------------------------- */}
      <div className="space-y-1.5">
        <div className="flex items-baseline justify-between gap-2">
          <Label htmlFor="impact-depth">Depth</Label>
          <span className="font-mono text-xs tabular-nums text-foreground">
            {formatNumber(value.maxDepth)} {value.maxDepth === 1 ? "hop" : "hops"}
          </span>
        </div>
        <input
          id="impact-depth"
          type="range"
          min={IMPACT_DEPTH_RANGE.min}
          max={IMPACT_DEPTH_RANGE.max}
          step={1}
          value={value.maxDepth}
          onChange={(event) => {
            onChange({ ...value, maxDepth: clampDepth(event.target.value) }, rootChosen);
          }}
          aria-describedby="impact-depth-hint"
          className={cn(
            "h-1.5 w-full cursor-pointer appearance-none rounded-full bg-secondary accent-primary",
            "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background",
          )}
        />
        <p id="impact-depth-hint" className="text-[11px] leading-relaxed text-muted-foreground">
          How many hops of callers to follow. Five is what a reviewer can still hold in their
          head; ten is the API's ceiling.
        </p>
      </div>

      {/* Relationship types --------------------------------------------- */}
      <fieldset className="space-y-1.5">
        <legend className="text-sm font-medium leading-none text-foreground">
          Relationship types
        </legend>
        <div className="flex flex-wrap gap-x-3 gap-y-1.5 pt-1">
          {IMPACT_RELATIONSHIP_TYPES.map((type) => {
            const style = RELATIONSHIP_COLORS[type];
            const checked = activeTypes === null || activeTypes.includes(type);
            return (
              <label
                key={type}
                className="flex cursor-pointer items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
              >
                <Checkbox
                  checked={checked}
                  onCheckedChange={(next) => {
                    toggleType(type, next);
                  }}
                  aria-label={`Follow ${style.label.toLowerCase()} edges`}
                />
                <span className={cn("rounded-sm border px-1 py-px leading-none", style.badge)}>
                  {style.label}
                </span>
              </label>
            );
          })}
        </div>
        <p className="text-[11px] leading-relaxed text-muted-foreground">
          {activeTypes === null
            ? "Following every dependency edge. Containment (a module defining a symbol) is never followed — a symbol's own module cannot break because of it."
            : `Following ${formatNumber(activeTypes.length)} of ${formatNumber(IMPACT_RELATIONSHIP_TYPES.length)} edge types.`}
        </p>
      </fieldset>

      {/* Actions --------------------------------------------------------- */}
      <div className="flex items-center gap-2">
        <Button type="submit" disabled={!rootChosen} loading={isRunning} className="flex-1">
          <Radar aria-hidden="true" />
          {isRunning ? "Analyzing…" : isDirty ? "Analyze" : "Re-run"}
        </Button>
        {onReset === undefined ? null : (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            aria-label="Clear the impact question"
            onClick={onReset}
            disabled={!rootChosen && value.maxDepth === DEFAULT_IMPACT_DEPTH}
          >
            <RotateCcw aria-hidden="true" />
          </Button>
        )}
      </div>

      {rootChosen ? null : (
        <p className="flex items-start gap-1.5 text-[11px] leading-relaxed text-muted-foreground">
          <Search aria-hidden="true" className="mt-px size-3 shrink-0" />
          Pick a symbol to begin. The API needs a root — a qualified name or an id — before it
          can walk anything.
        </p>
      )}
    </form>
  );
}

export default ImpactForm;
