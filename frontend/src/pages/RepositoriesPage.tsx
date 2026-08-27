/**
 * Every repository CodeLens is connected to, and the two things you do from here: find one, or
 * connect another.
 *
 * ## Where each filter is applied, and why it matters
 *
 * `GET /repositories` filters on `q`, `analysis_enabled`, `installation_id` and
 * `include_inactive`, and paginates. Those four are therefore **server-side**: they narrow the
 * whole collection and the pager stays truthful.
 *
 * Language, risk band and "has it ever been indexed" have no query parameter, so they are
 * **page-local** — applied to the twenty rows currently on screen. That is a real limitation and
 * the toolbar says so out loud rather than implying a whole-collection search: a filter that
 * quietly searches one page while looking like it searches everything is how someone concludes
 * a repository is not connected when it is on page three. The risk band additionally *cannot*
 * be a server filter today: it is derived from `GET /repositories/{id}/health`, one request per
 * repository, so it only exists for rows that have been fetched.
 *
 * ## One batch, not N waterfalls
 *
 * `RepositoryRead` carries no health score and no open-PR count. Rather than let each card fetch
 * its own — a hidden fan-out that would fire again on every remount — this page asks for both in
 * two `useQueries` batches keyed with the same `queryKeys` the hooks layer uses, so the entries
 * are shared with `useRepositoryHealth` anywhere else in the app, and hands each card its slice
 * as `RepositoryMetrics`. Health is only requested for repositories that have actually been
 * indexed; the rest have nothing to score.
 *
 * ## URL as state
 *
 * Search, filters, view and page all live in the query string, so a filtered view is a link you
 * can send someone, the back button works, and a reload lands where you were. Nothing about this
 * screen is remembered in a store.
 */

import { useQueries } from "@tanstack/react-query";
import {
  FolderGit2,
  Info,
  LayoutGrid,
  Plus,
  RotateCcw,
  Rows3,
  Search,
  SlidersHorizontal,
} from "lucide-react";
import * as React from "react";
import { useSearchParams } from "react-router-dom";

import { repositories as repositoriesApi } from "@/api";
import { queryKeys } from "@/app/query-keys";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Kbd } from "@/components/ui/kbd";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Separator } from "@/components/ui/separator";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { ConnectRepositoryDialog } from "@/features/repositories/ConnectRepositoryDialog";
import { InstallationBanner } from "@/features/repositories/InstallationBanner";
import type { RepositoryMetrics } from "@/features/repositories/RepositoryCard";
import {
  RepositoryList,
  type RepositoryListView,
} from "@/features/repositories/RepositoryList";
import { useDebounce } from "@/hooks/useDebounce";
import {
  useAnalyzeRepository,
  useInstallations,
  useRepositoryList,
} from "@/hooks/useRepositories";
import {
  DEFAULT_PAGE_SIZE,
  LANGUAGE_LABELS,
  RISK_COLORS,
  RISK_LEVELS,
  type LanguageValue,
  type RiskLevelValue,
} from "@/lib/constants";
import { formatNumber } from "@/lib/format";
import { riskLevelFromScore } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { Repository, RepositoryHealth, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* URL state                                                                  */
/* -------------------------------------------------------------------------- */

const PARAM_QUERY = "q";
const PARAM_VIEW = "view";
const PARAM_PAGE = "page";
const PARAM_LANGUAGE = "lang";
const PARAM_RISK = "risk";
const PARAM_INDEXED = "indexed";
const PARAM_ANALYSIS = "analysis";
const PARAM_INACTIVE = "inactive";

/** Sentinel used by every filter `<Select>`; Radix rejects an empty option value. */
const ANY = "any";

/** Tri-state for the two boolean-ish page-local filters. */
type YesNoAny = typeof ANY | "yes" | "no";

/** Only one page of open pull requests is needed — `total` is the whole answer. */

/** Health and PR counts change on a job boundary, not on a keystroke. */
const METRIC_STALE_TIME_MS = 60_000;

function readView(value: string | null): RepositoryListView {
  return value === "table" ? "table" : "grid";
}

function readPage(value: string | null): number {
  const parsed = Number.parseInt(value ?? "", 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 1;
}

function readYesNoAny(value: string | null): YesNoAny {
  return value === "yes" || value === "no" ? value : ANY;
}

function readRisk(value: string | null): RiskLevelValue | typeof ANY {
  return (RISK_LEVELS as readonly string[]).includes(value ?? "") ? (value as RiskLevelValue) : ANY;
}

/** Human label for a `primary_language` string that may not be a known `Language`. */
function languageLabel(value: string): string {
  return LANGUAGE_LABELS[value as LanguageValue] ?? value;
}

/**
 * The risk band a health score implies.
 *
 * `health_score` runs the other way from risk — 90 is good — so the band is read off the
 * inverse. Returns `null` when there is no indexed snapshot to score.
 */
function riskBand(repository: Repository, health: RepositoryHealth | null): RiskLevelValue | null {
  if (repository.last_indexed_at == null) {
    return null;
  }
  const score = health?.health_score;
  if (score == null) {
    return null;
  }
  return riskLevelFromScore(100 - score);
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

export default function RepositoriesPage(): React.JSX.Element {
  const [searchParams, setSearchParams] = useSearchParams();
  const searchInputRef = React.useRef<HTMLInputElement>(null);
  const [connectOpen, setConnectOpen] = React.useState(false);

  /* ---- URL-backed state ------------------------------------------------ */

  const urlQuery = searchParams.get(PARAM_QUERY) ?? "";
  const view = readView(searchParams.get(PARAM_VIEW));
  const urlPage = readPage(searchParams.get(PARAM_PAGE));
  const languageFilter = searchParams.get(PARAM_LANGUAGE) ?? ANY;
  const riskFilter = readRisk(searchParams.get(PARAM_RISK));
  const indexedFilter = readYesNoAny(searchParams.get(PARAM_INDEXED));
  const analysisFilter = readYesNoAny(searchParams.get(PARAM_ANALYSIS));
  const includeInactive = searchParams.get(PARAM_INACTIVE) === "1";

  const [term, setTerm] = React.useState(urlQuery);
  const debouncedTerm = useDebounce(term);
  const settledQuery = debouncedTerm.trim();

  /** Write one or more params, dropping empties and returning to page 1 for a new result set. */
  const applyParams = React.useCallback(
    (changes: Record<string, string | null>, options?: { keepPage?: boolean }) => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          for (const [key, value] of Object.entries(changes)) {
            if (value === null || value === "") {
              next.delete(key);
            } else {
              next.set(key, value);
            }
          }
          if (options?.keepPage !== true) {
            next.delete(PARAM_PAGE);
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  // The typed term reaches the URL only once it settles, so a search does not fill the history
  // stack with every keystroke.
  React.useEffect(() => {
    if (settledQuery === urlQuery) {
      return;
    }
    applyParams({ [PARAM_QUERY]: settledQuery });
  }, [settledQuery, urlQuery, applyParams]);

  // While the debounce is still catching up the URL, the request must already use page 1 —
  // otherwise a search from page 3 fetches page 3 of the new result set and then page 1.
  const page = settledQuery === urlQuery ? urlPage : 1;

  const clientFilterActive =
    languageFilter !== ANY || riskFilter !== ANY || indexedFilter !== ANY;
  const anyFilterActive =
    clientFilterActive || analysisFilter !== ANY || includeInactive || settledQuery !== "";

  /* ---- `/` focuses the search box -------------------------------------- */

  React.useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key !== "/" || event.defaultPrevented || event.metaKey || event.ctrlKey) {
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
      searchInputRef.current?.focus();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
    };
  }, []);

  /* ---- Server-side list ------------------------------------------------ */

  const listParams = React.useMemo(
    () => ({
      page,
      page_size: DEFAULT_PAGE_SIZE,
      ...(settledQuery === "" ? {} : { q: settledQuery }),
      ...(analysisFilter === ANY ? {} : { analysis_enabled: analysisFilter === "yes" }),
      ...(includeInactive ? { include_inactive: true } : {}),
    }),
    [page, settledQuery, analysisFilter, includeInactive],
  );

  const listQuery = useRepositoryList(listParams, { staleTime: 15_000 });
  const items = listQuery.data?.items ?? [];
  const total = listQuery.data?.total ?? 0;
  const pageCount = listQuery.data?.pages ?? 0;

  const installationsQuery = useInstallations({ include_deleted: false });
  const liveInstallations = (installationsQuery.data ?? []).filter(
    (installation) => installation.deleted_at == null,
  );

  /* ---- Batched per-repository metrics ---------------------------------- */

  const healthQueries = useQueries({
    queries: items.map((repository) => ({
      queryKey: queryKeys.repositories.health(repository.id),
      queryFn: () => repositoriesApi.health(repository.id),
      // Nothing to score before the first index, and the request would only return zeroes.
      enabled: repository.last_indexed_at != null,
      staleTime: METRIC_STALE_TIME_MS,
      // A failed scorecard must not bury the list under twenty toasts; the ring just stays empty.
      meta: { silenceError: true },
    })),
  });

  // The open-PR count is NOT fetched per repository.
  //
  // It used to be: one `pull-requests?page_size=1` request per row, purely to read
  // `total`. On an account with 48 connected repositories that was 48 requests on every
  // visit to this page, which on its own came within a rounding error of the 120/minute
  // rate limit and tripped it as soon as you navigated away and back.
  //
  // `RepositoryListItem.open_pr_count` is already in the list payload, so every one of
  // those requests was asking the API for a number it had just been given. The health
  // scorecard genuinely is a separate endpoint and is still fetched -- but only for
  // repositories that have actually been indexed (see `enabled` above), because there
  // is nothing to score before that.
  const metrics = new Map<UUID, RepositoryMetrics>();
  let metricsPending = false;
  items.forEach((repository, index) => {
    const health = healthQueries[index];
    const indexed = repository.last_indexed_at != null;
    const healthPending = indexed && health?.isPending === true;
    if (healthPending) {
      metricsPending = true;
    }
    metrics.set(repository.id, {
      health: health?.data ?? null,
      openPrCount: repository.open_pr_count ?? null,
      isLoading: healthPending,
    });
  });

  /* ---- Page-local filters --------------------------------------------- */

  const languageOptions = Array.from(
    new Set(items.map((repository) => repository.primary_language ?? "unknown")),
  ).sort((a, b) => languageLabel(a).localeCompare(languageLabel(b)));

  const visible = items.filter((repository) => {
    if (languageFilter !== ANY && (repository.primary_language ?? "unknown") !== languageFilter) {
      return false;
    }
    if (indexedFilter === "yes" && repository.last_indexed_at == null) {
      return false;
    }
    if (indexedFilter === "no" && repository.last_indexed_at != null) {
      return false;
    }
    if (riskFilter !== ANY) {
      const band = riskBand(repository, metrics.get(repository.id)?.health ?? null);
      if (band !== riskFilter) {
        return false;
      }
    }
    return true;
  });

  /* ---- Analyze --------------------------------------------------------- */

  const analyze = useAnalyzeRepository();
  const analyzingId = analyze.isPending ? (analyze.variables?.repositoryId ?? null) : null;

  const handleAnalyze = React.useCallback(
    (repository: Repository) => {
      analyze.mutate({ repositoryId: repository.id });
    },
    [analyze],
  );

  const clearFilters = React.useCallback(() => {
    setTerm("");
    setSearchParams(
      (current) => {
        const next = new URLSearchParams(current);
        for (const key of [
          PARAM_QUERY,
          PARAM_PAGE,
          PARAM_LANGUAGE,
          PARAM_RISK,
          PARAM_INDEXED,
          PARAM_ANALYSIS,
          PARAM_INACTIVE,
        ]) {
          next.delete(key);
        }
        return next;
      },
      { replace: true },
    );
  }, [setSearchParams]);

  /* ---- Render ---------------------------------------------------------- */

  const showInstallBanner =
    !installationsQuery.isPending && liveInstallations.length === 0 && !installationsQuery.isError;

  return (
    <div className="mx-auto w-full max-w-7xl space-y-4 p-4 sm:p-6">
      {/* Header ----------------------------------------------------------- */}
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <h1 className="text-xl font-semibold tracking-tight text-foreground">Repositories</h1>
          <p className="text-sm text-muted-foreground">
            {listQuery.isPending
              ? "Loading the connected repositories…"
              : `${formatNumber(total)} connected. Connecting registers a repository; indexing is a separate step.`}
          </p>
        </div>
        <Button
          onClick={() => {
            setConnectOpen(true);
          }}
        >
          <Plus aria-hidden />
          Connect repository
        </Button>
      </header>

      {showInstallBanner ? <InstallationBanner /> : null}

      {/* Toolbar ---------------------------------------------------------- */}
      <div className="space-y-2.5 rounded-lg border border-border bg-card/40 p-3">
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative min-w-[14rem] flex-1">
            <Search
              className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
              aria-hidden
            />
            <Input
              ref={searchInputRef}
              type="search"
              value={term}
              placeholder="Search by name or owner/name…"
              aria-label="Search repositories"
              className="pl-9 pr-12"
              onChange={(event) => {
                setTerm(event.target.value);
              }}
              onKeyDown={(event) => {
                if (event.key === "Escape" && term !== "") {
                  event.preventDefault();
                  setTerm("");
                }
              }}
            />
            {term === "" ? (
              <Kbd className="absolute right-2.5 top-1/2 -translate-y-1/2">/</Kbd>
            ) : null}
          </div>

          <Separator orientation="vertical" className="hidden h-6 sm:block" />

          <div
            role="group"
            aria-label="List layout"
            className="flex items-center gap-0.5 rounded-md border border-border bg-background p-0.5"
          >
            <SimpleTooltip label="Cards">
              <Button
                variant={view === "grid" ? "secondary" : "ghost"}
                size="icon"
                aria-label="Show as cards"
                aria-pressed={view === "grid"}
                className="size-7"
                onClick={() => {
                  applyParams({ [PARAM_VIEW]: "grid" }, { keepPage: true });
                }}
              >
                <LayoutGrid aria-hidden />
              </Button>
            </SimpleTooltip>
            <SimpleTooltip label="Table">
              <Button
                variant={view === "table" ? "secondary" : "ghost"}
                size="icon"
                aria-label="Show as a table"
                aria-pressed={view === "table"}
                className="size-7"
                onClick={() => {
                  applyParams({ [PARAM_VIEW]: "table" }, { keepPage: true });
                }}
              >
                <Rows3 aria-hidden />
              </Button>
            </SimpleTooltip>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <SlidersHorizontal className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />

          <Select
            value={languageFilter}
            onValueChange={(next) => {
              applyParams({ [PARAM_LANGUAGE]: next === ANY ? null : next });
            }}
          >
            <SelectTrigger className="h-8 w-[10.5rem]" aria-label="Filter by language">
              <SelectValue placeholder="Any language" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ANY}>Any language</SelectItem>
              {languageOptions.map((language) => (
                <SelectItem key={language} value={language}>
                  {languageLabel(language)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          <Select
            value={riskFilter}
            onValueChange={(next) => {
              applyParams({ [PARAM_RISK]: next === ANY ? null : next });
            }}
          >
            <SelectTrigger className="h-8 w-[9.5rem]" aria-label="Filter by risk band">
              <SelectValue placeholder="Any risk" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ANY}>Any risk</SelectItem>
              {RISK_LEVELS.map((level) => (
                <SelectItem key={level} value={level}>
                  {RISK_COLORS[level].label} risk
                </SelectItem>
              ))}
            </SelectContent>
          </Select>

          <Select
            value={indexedFilter}
            onValueChange={(next) => {
              applyParams({ [PARAM_INDEXED]: next === ANY ? null : next });
            }}
          >
            <SelectTrigger className="h-8 w-[9.5rem]" aria-label="Filter by index state">
              <SelectValue placeholder="Indexed or not" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ANY}>Indexed or not</SelectItem>
              <SelectItem value="yes">Indexed</SelectItem>
              <SelectItem value="no">Never indexed</SelectItem>
            </SelectContent>
          </Select>

          <Select
            value={analysisFilter}
            onValueChange={(next) => {
              applyParams({ [PARAM_ANALYSIS]: next === ANY ? null : next });
            }}
          >
            <SelectTrigger className="h-8 w-[10rem]" aria-label="Filter by analysis switch">
              <SelectValue placeholder="Any analysis state" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ANY}>Any analysis state</SelectItem>
              <SelectItem value="yes">Analysis on</SelectItem>
              <SelectItem value="no">Analysis paused</SelectItem>
            </SelectContent>
          </Select>

          <Button
            variant={includeInactive ? "secondary" : "outline"}
            size="sm"
            aria-pressed={includeInactive}
            onClick={() => {
              applyParams({ [PARAM_INACTIVE]: includeInactive ? null : "1" });
            }}
          >
            Show disconnected
          </Button>

          {anyFilterActive ? (
            <Button variant="ghost" size="sm" onClick={clearFilters}>
              <RotateCcw aria-hidden />
              Clear
            </Button>
          ) : null}

          <div className="ml-auto flex items-center gap-2 text-xs text-muted-foreground">
            {clientFilterActive ? (
              <SimpleTooltip label="The API cannot filter on language, risk or index state, so these three narrow the rows already on this page rather than the whole collection.">
                <Badge variant="outline" className="gap-1 font-normal">
                  <Info aria-hidden />
                  {visible.length === items.length
                    ? "Page-local filter"
                    : `${formatNumber(visible.length)} of ${formatNumber(items.length)} on this page`}
                </Badge>
              </SimpleTooltip>
            ) : null}
            {pageCount > 1 ? (
              <span className="tabular-nums">
                Page {formatNumber(page)} of {formatNumber(pageCount)}
              </span>
            ) : null}
          </div>
        </div>
      </div>

      {/* The list --------------------------------------------------------- */}
      <RepositoryList
        repositories={visible}
        metrics={metrics}
        view={view}
        isLoading={listQuery.isPending || (riskFilter !== ANY && metricsPending)}
        error={listQuery.isError ? listQuery.error : undefined}
        onRetry={() => {
          void listQuery.refetch();
        }}
        onAnalyze={handleAnalyze}
        analyzingId={analyzingId}
        skeletonCount={view === "grid" ? 6 : 8}
        emptyTitle={
          anyFilterActive ? "No repository matches these filters" : "No repositories connected yet"
        }
        emptyDescription={
          anyFilterActive
            ? "Language, risk and index state are narrowed within this page — clearing them, or moving to another page, may find it."
            : "Connect one from your GitHub App installation, or from any public clone URL. CodeLens indexes it on request and starts reviewing its pull requests."
        }
        emptyAction={
          anyFilterActive ? undefined : (
            <Button
              onClick={() => {
                setConnectOpen(true);
              }}
            >
              <Plus aria-hidden />
              Connect repository
            </Button>
          )
        }
        emptySecondaryAction={
          anyFilterActive ? (
            <Button variant="outline" onClick={clearFilters}>
              <RotateCcw aria-hidden />
              Clear filters
            </Button>
          ) : undefined
        }
      />

      {/* Pagination ------------------------------------------------------- */}
      {pageCount > 1 ? (
        <nav
          aria-label="Repository pages"
          className="flex flex-wrap items-center justify-between gap-3 border-t border-border pt-3"
        >
          <p className="text-xs text-muted-foreground">
            <FolderGit2 className="mr-1.5 inline size-3.5 align-[-2px]" aria-hidden />
            {formatNumber(total)} repositories · {formatNumber(DEFAULT_PAGE_SIZE)} per page
          </p>
          <div className="flex items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              disabled={page <= 1}
              onClick={() => {
                applyParams({ [PARAM_PAGE]: String(Math.max(1, page - 1)) }, { keepPage: true });
              }}
            >
              Previous
            </Button>
            <span
              className={cn("min-w-[5.5rem] text-center text-xs tabular-nums text-muted-foreground")}
            >
              {formatNumber(page)} / {formatNumber(pageCount)}
            </span>
            <Button
              variant="outline"
              size="sm"
              disabled={page >= pageCount}
              onClick={() => {
                applyParams(
                  { [PARAM_PAGE]: String(Math.min(pageCount, page + 1)) },
                  { keepPage: true },
                );
              }}
            >
              Next
            </Button>
          </div>
        </nav>
      ) : null}

      {/*
        No `onConnected`: the mutation hook already invalidates the list and raises the toast, and
        closing on the first success would cut short a session of reconnecting several rows from
        the installation tab. The manual tab closes itself, because that form is one-and-done.
      */}
      <ConnectRepositoryDialog open={connectOpen} onOpenChange={setConnectOpen} />
    </div>
  );
}
