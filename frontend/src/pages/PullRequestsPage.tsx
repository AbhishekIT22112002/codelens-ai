/**
 * `/repositories/:repoId/pulls` — every pull request CodeLens has seen for one repository.
 *
 * ## Filtering is client-side on purpose, except for status
 *
 * The API paginates and accepts exactly one filter: `status`. So status goes to the server
 * (where it is cheap and correct across pages) and the risk-level filter is applied to the
 * page in hand. That asymmetry is stated in the UI rather than hidden: filtering by risk
 * narrows *this page*, and the row count says so. The alternative — pretending to filter the
 * whole set — would quietly lie about how many high-risk PRs are open.
 *
 * ## Why it polls
 *
 * `analysis_status` is denormalised onto every row, so a page that contains a running analysis
 * can watch it finish with one request per interval instead of one job subscription per PR.
 * Polling stops the moment no row is `pending` or `running` — see `usePullRequestList`.
 */

import { FilterX, GitPullRequest, RefreshCw } from "lucide-react";
import * as React from "react";
import { useParams, useSearchParams } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { PullRequestTable } from "@/features/pull-requests/PullRequestTable";
import { useMutation, useQueryClient } from "@tanstack/react-query";

import { pullRequests as pullRequestsApi } from "@/api";
import { queryKeys } from "@/app/query-keys";
import { toast } from "@/components/ui/toast";
import { usePullRequestList } from "@/hooks/usePullRequests";
import { useRepository } from "@/hooks/useRepositories";
import {
  DEFAULT_PAGE_SIZE,
  PULL_REQUEST_STATUS_LABELS,
  RISK_LEVELS,
  type PullRequestStatusValue,
  type RiskLevelValue,
} from "@/lib/constants";
import { formatNumber } from "@/lib/format";
import { riskLevelFromScore, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { PullRequest, PullRequestListParams, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* URL state                                                                  */
/* -------------------------------------------------------------------------- */

const ANY = "any";

/** Query-parameter names. The URL is the filter state, so a filtered view is shareable. */
const PARAM = {
  status: "status",
  risk: "risk",
  page: "page",
} as const;

function readStatus(params: URLSearchParams): PullRequestStatusValue | null {
  const value = params.get(PARAM.status);
  return value === "open" || value === "closed" || value === "merged" ? value : null;
}

function readRisk(params: URLSearchParams): RiskLevelValue | null {
  const value = params.get(PARAM.risk) ?? "";
  return (RISK_LEVELS as readonly string[]).includes(value) ? (value as RiskLevelValue) : null;
}

function readPage(params: URLSearchParams): number {
  const parsed = Number.parseInt(params.get(PARAM.page) ?? "1", 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 1;
}

/**
 * Risk level of a row, for the client-side filter.
 *
 * `risk_level` from the API wins; a row with a score but no level falls back to
 * `riskLevelFromScore`, which mirrors `app/services/risk/weights.py::level_for_score` exactly,
 * so the client classifies but never re-scores. A row with neither has not been analysed and
 * matches no risk filter at all — that is the point of filtering by risk.
 */
function rowRiskLevel(pr: PullRequest): RiskLevelValue | null {
  if (pr.risk_level != null) {
    return pr.risk_level;
  }
  return typeof pr.risk_score === "number" ? riskLevelFromScore(pr.risk_score) : null;
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

export default function PullRequestsPage(): React.JSX.Element {
  const { repoId } = useParams<{ repoId: string }>();
  const repositoryId = repoId as UUID | undefined;
  const [searchParams, setSearchParams] = useSearchParams();

  const status = readStatus(searchParams);
  const risk = readRisk(searchParams);
  const page = readPage(searchParams);

  const listParams: PullRequestListParams = React.useMemo(
    () => ({
      page,
      page_size: DEFAULT_PAGE_SIZE,
      ...(status === null ? {} : { status }),
    }),
    [page, status],
  );

  const repositoryQuery = useRepository(repositoryId);
  const pullRequestsQuery = usePullRequestList(repositoryId, listParams, {
    pollWhileAnalyzing: true,
  });

  const pageData = pullRequestsQuery.data;
  // Memoised so the `?? []` fallback is not a fresh array on every render, which would
  // invalidate the filter memo below on renders where nothing changed.
  const items = React.useMemo(() => pageData?.items ?? [], [pageData]);
  const total = pageData?.total ?? 0;
  const pages = pageData?.pages ?? 0;

  const visible = React.useMemo(
    () => (risk === null ? items : items.filter((pr) => rowRiskLevel(pr) === risk)),
    [items, risk],
  );

  /** Write one parameter, resetting the page whenever a filter changes. */
  const updateParam = React.useCallback(
    (key: string, value: string | null) => {
      setSearchParams(
        (previous) => {
          const next = new URLSearchParams(previous);
          if (value === null) {
            next.delete(key);
          } else {
            next.set(key, value);
          }
          if (key !== PARAM.page) {
            next.delete(PARAM.page);
          }
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const clearFilters = React.useCallback(() => {
    setSearchParams(new URLSearchParams(), { replace: true });
  }, [setSearchParams]);

  const hasFilters = status !== null || risk !== null;

  // Re-read open pull requests from GitHub.
  //
  // Pull requests arrive by webhook, so a failed delivery, an App installed after a pull
  // request was already open, or a minute of downtime leaves one permanently invisible
  // with nothing on the page to suggest anything is missing. This is the way to ask again.
  const queryClient = useQueryClient();
  const resync = useMutation({
    mutationFn: () => pullRequestsApi.sync(repositoryId as UUID),
    meta: { errorMessage: "Could not re-read pull requests from GitHub." },
    onSuccess: (page) => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.pullRequests.listsForRepository(repositoryId as UUID),
      });
      toast.success(
        page.total === 0
          ? "No open pull requests on GitHub."
          : `${page.total} open pull request${page.total === 1 ? "" : "s"} on GitHub.`,
      );
    },
  });

  const refreshButton = (
    <Button
      variant="outline"
      size="sm"
      loading={resync.isPending}
      onClick={() => {
        resync.mutate();
      }}
    >
      <RefreshCw aria-hidden="true" />
      Refresh from GitHub
    </Button>
  );

  const clearButton = (
    <Button variant="outline" size="sm" onClick={clearFilters}>
      <FilterX aria-hidden="true" />
      Clear filters
    </Button>
  );

  return (
    <div className="flex flex-col gap-4 p-4 sm:p-6">
      {/* Heading -------------------------------------------------------- */}
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div className="space-y-1">
          <h1 className="flex items-center gap-2 text-lg font-semibold tracking-tight text-foreground">
            <GitPullRequest className="size-5 text-muted-foreground" aria-hidden="true" />
            Pull requests
          </h1>
          <p className="text-sm text-muted-foreground">
            {repositoryQuery.data === undefined
              ? "Every pull request CodeLens has analysed for this repository."
              : `Every pull request CodeLens has analysed for ${repositoryQuery.data.full_name}.`}
          </p>
        </div>

        {/* Filters ----------------------------------------------------- */}
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <span className="sr-only sm:not-sr-only">Status</span>
            <Select
              value={status ?? ANY}
              onValueChange={(value) => {
                updateParam(PARAM.status, value === ANY ? null : value);
              }}
            >
              <SelectTrigger className="h-8 w-[8.5rem] text-xs" aria-label="Filter by status">
                <SelectValue placeholder="Any status" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ANY}>Any status</SelectItem>
                {(["open", "merged", "closed"] as const).map((value) => (
                  <SelectItem key={value} value={value}>
                    {PULL_REQUEST_STATUS_LABELS[value]}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <span className="sr-only sm:not-sr-only">Risk</span>
            <Select
              value={risk ?? ANY}
              onValueChange={(value) => {
                updateParam(PARAM.risk, value === ANY ? null : value);
              }}
            >
              <SelectTrigger className="h-8 w-[8.5rem] text-xs" aria-label="Filter by risk level">
                <SelectValue placeholder="Any risk" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ANY}>Any risk</SelectItem>
                {[...RISK_LEVELS].reverse().map((level) => (
                  <SelectItem key={level} value={level}>
                    <span className="flex items-center gap-2">
                      <span
                        aria-hidden="true"
                        className={cn("size-2 rounded-full", riskTone(level).dot)}
                      />
                      {riskTone(level).label}
                    </span>
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>

          {hasFilters ? clearButton : null}
          {refreshButton}
        </div>
      </header>

      {/* Result count -------------------------------------------------- */}
      {pullRequestsQuery.isLoading ? null : (
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <Badge variant="secondary" className="tabular-nums">
            {`${formatNumber(visible.length)} shown`}
          </Badge>
          <span>
            {risk === null
              ? `of ${formatNumber(total)} ${total === 1 ? "pull request" : "pull requests"}`
              : `of ${formatNumber(items.length)} on this page — the risk filter applies to the loaded page, not to all ${formatNumber(total)}`}
          </span>
        </div>
      )}

      {/* Table --------------------------------------------------------- */}
      <PullRequestTable
        pullRequests={visible}
        repositoryId={repositoryId ?? ("" as UUID)}
        isLoading={pullRequestsQuery.isLoading}
        error={pullRequestsQuery.error}
        onRetry={() => {
          void pullRequestsQuery.refetch();
        }}
        emptyTitle={hasFilters ? "No pull requests match these filters" : "No pull requests yet"}
        emptyDescription={
          hasFilters
            ? "Widen the filters, or clear them to see everything CodeLens has seen for this repository."
            : "CodeLens records a pull request the first time GitHub sends a webhook for it. Open one, or push to an existing branch, and it will appear here."
        }
        emptyAction={hasFilters ? clearButton : undefined}
      />

      {/* Pagination ---------------------------------------------------- */}
      {pages > 1 ? (
        <nav className="flex items-center justify-between gap-4" aria-label="Pagination">
          <span className="text-xs text-muted-foreground">
            {`Page ${formatNumber(page)} of ${formatNumber(pages)}`}
          </span>
          <div className="flex items-center gap-2">
            <Button
              variant="outline"
              size="sm"
              disabled={page <= 1}
              onClick={() => {
                updateParam(PARAM.page, String(page - 1));
              }}
            >
              Previous
            </Button>
            <Button
              variant="outline"
              size="sm"
              disabled={page >= pages}
              onClick={() => {
                updateParam(PARAM.page, String(page + 1));
              }}
            >
              Next
            </Button>
          </div>
        </nav>
      ) : null}
    </div>
  );
}
