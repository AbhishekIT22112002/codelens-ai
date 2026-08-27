/**
 * The dashboard: one screen for "is anything on fire, and where".
 *
 * The GitHub pull request is the primary interface for this product — a developer should
 * never *need* to come here to review a change. This page therefore answers the one question
 * GitHub cannot: what does the risk look like across all of it, at once.
 *
 * ## Why the numbers are what they are
 *
 * There is no organisation-wide aggregate endpoint (`docs/openapi.json`, 39 paths), so every
 * figure here is composed client-side out of per-repository calls, and each one says exactly
 * what it counted:
 *
 * | Tile                | Source                                                            |
 * | ------------------- | ----------------------------------------------------------------- |
 * | Repositories        | `Page.total` from `GET /repositories` — exact, not sampled          |
 * | Open pull requests  | Σ `Page.total` of `GET …/pull-requests?status=open` — exact per repo|
 * | Average risk        | mean `risk_score` over analysed open pull requests                 |
 * | High-risk modules   | Σ `high_risk_modules.length` from `GET …/health`                    |
 * | Findings this week   | Σ `findings_count` over open PRs updated in the last 7 days         |
 *
 * ## Why the fan-out is bounded
 *
 * Two requests per repository is fine for a dozen and hostile for a hundred, so the
 * composition covers the first {@link DASHBOARD_REPOSITORY_LIMIT} repositories (the API
 * returns them ordered by `full_name`) and the page *says so* when there are more. A tile
 * that quietly under-counts is worse than one that admits its window.
 *
 * `useQueries` rather than the `hooks/` wrappers, because the fan-out width is only known at
 * render time and React forbids calling a hook in a loop. The query keys come from the same
 * `queryKeys` factory, so these reads share one cache with `useRepositoryHealth` and
 * `usePullRequestList` — opening a repository afterwards is instant, and a finished index job
 * invalidates these entries too.
 */

import { useQueries } from "@tanstack/react-query";
import {
  AlertTriangle,
  Bug,
  FolderGit2,
  GitPullRequest,
  Plus,
  ShieldAlert,
  Sparkles,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { pullRequests as pullRequestsApi, repositories as repositoriesApi } from "@/api";
import { queryKeys } from "@/app/query-keys";
import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { LoadingState } from "@/components/common/LoadingState";
import { StatCard } from "@/components/common/StatCard";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { RecentPullRequests } from "@/features/repositories/RecentPullRequests";
import { useRepositoryList } from "@/hooks/useRepositories";
import { RISK_COLORS } from "@/lib/constants";
import { formatNumber, truncateMiddle } from "@/lib/format";
import { riskLevelFromScore, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type {
  HighRiskModule,
  PullRequest,
  PullRequestListParams,
  Repository,
  RepositoryHealth,
  UUID,
} from "@/types";

/* -------------------------------------------------------------------------- */
/* Tuning                                                                     */
/* -------------------------------------------------------------------------- */

/** Repositories the cross-repository aggregates are composed over. */
// Every connected repository, not the first twelve.
//
// The dashboard used to fetch 12 and fan a pull-request request out to each. Two things
// were wrong with that. Repositories are ordered by full_name, so on an account with 48
// the dashboard could only ever see the alphabetically-first quarter -- an open pull
// request on anything later simply did not appear, with nothing to suggest it existed.
// And it cost 12 requests to learn a number the list already knows.
//
// RepositoryRead.open_pr_count now comes back with the list, so the count needs no
// requests at all and the rows are fetched only from repositories that actually have
// one. On a typical account that is one request instead of twelve, and it sees all 48.
const DASHBOARD_REPOSITORY_LIMIT = 100;

/** Open pull requests read per repository, for the risk average and the table. */
const OPEN_PR_SAMPLE = 20;

/** Window for "this week", in days. */
const FINDINGS_WINDOW_DAYS = 7;

/** Rows in the cross-repository watch list. */
const WATCH_LIST_SIZE = 6;

/** Pull requests shown in the table. */
const RECENT_PR_COUNT = 8;

const OPEN_PR_PARAMS: PullRequestListParams = {
  status: "open",
  page: 1,
  page_size: OPEN_PR_SAMPLE,
};

/* -------------------------------------------------------------------------- */
/* Watch list                                                                 */
/* -------------------------------------------------------------------------- */

/**
 * Placeholder for a tile whose figure is still being composed.
 *
 * The repository list has already landed by the time these render, so the tile's label and
 * icon are real and only the number is missing — a skeleton in the number's place keeps the
 * row from reflowing when it arrives.
 */
function PendingFigure(): React.JSX.Element {
  return <Skeleton className="h-6 w-14" />;
}

/** One high-risk module, with the repository it belongs to. */
interface WatchEntry {
  repository: Repository;
  module: HighRiskModule;
}

function WatchList({
  entries,
  isLoading,
}: {
  entries: readonly WatchEntry[];
  isLoading: boolean;
}): React.JSX.Element {
  return (
    <Card className="flex flex-col">
      <CardHeader className="pb-2">
        <CardTitle className="flex items-center gap-1.5 text-sm">
          <AlertTriangle className="size-3.5 text-risk-high" aria-hidden="true" />
          Where the risk is
        </CardTitle>
        <CardDescription>
          The highest-scoring modules across your repositories, with the reason each was flagged.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex-1">
        {isLoading ? (
          <div className="space-y-3" role="status" aria-label="Loading high-risk modules">
            {[0, 1, 2, 3, 4].map((index) => (
              <div key={index} className="space-y-1.5">
                <Skeleton className="h-3 w-4/5" />
                <Skeleton className="h-2.5 w-2/3" />
              </div>
            ))}
          </div>
        ) : entries.length === 0 ? (
          <EmptyState
            icon={Sparkles}
            size="sm"
            bordered={false}
            title="Nothing flagged"
            description="No module in the repositories sampled here combines high complexity with heavy churn."
          />
        ) : (
          <ul className="space-y-2.5">
            {entries.map((entry) => {
              const tone = riskTone(riskLevelFromScore(entry.module.risk_score));
              return (
                <li key={`${entry.repository.id}:${entry.module.path}`} className="min-w-0">
                  <div className="flex items-baseline gap-2">
                    <span
                      aria-hidden="true"
                      className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", tone.dot)}
                    />
                    <SimpleTooltip label={entry.module.path} side="top" align="start">
                      <Link
                        to={`${repositorySectionPath(entry.repository.id, "code")}?path=${encodeURIComponent(entry.module.path)}`}
                        className="min-w-0 flex-1 truncate rounded-sm font-mono text-xs text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      >
                        {truncateMiddle(entry.module.path, 34)}
                      </Link>
                    </SimpleTooltip>
                    <span className={cn("shrink-0 font-mono text-xs tabular-nums", tone.text)}>
                      {formatNumber(entry.module.risk_score ?? 0, 0)}
                    </span>
                  </div>
                  <p className="ml-3.5 truncate text-[11px] text-muted-foreground">
                    <Link
                      to={repositorySectionPath(entry.repository.id, "")}
                      className="rounded-sm underline-offset-4 hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    >
                      {entry.repository.full_name}
                    </Link>
                    {entry.module.reason === null || entry.module.reason === undefined
                      ? null
                      : ` — ${entry.module.reason}`}
                  </p>
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

export default function DashboardPage(): React.JSX.Element {
  const repositoryListQuery = useRepositoryList({ page: 1, page_size: DASHBOARD_REPOSITORY_LIMIT });

  const repositories = repositoryListQuery.data?.items ?? [];
  const totalRepositories = repositoryListQuery.data?.total ?? repositories.length;

  /* ---- Fan-out -------------------------------------------------------- */

  // Only repositories that actually have an open pull request are asked for the rows.
  const withOpenPullRequests = repositories.filter(
    (repository) => (repository.open_pr_count ?? 0) > 0,
  );

  const pullRequestResults = useQueries({
    queries: withOpenPullRequests.map((repository) => ({
      queryKey: queryKeys.pullRequests.list(repository.id, OPEN_PR_PARAMS),
      queryFn: () => pullRequestsApi.list(repository.id, OPEN_PR_PARAMS),
      // One toast per repository would bury the page; the tiles degrade instead.
      meta: { silenceError: true },
    })),
  });

  // Health is a real endpoint with no cheaper source, so it stays a fan-out -- but only
  // over repositories that have been indexed. There is nothing to score before that, and
  // on a fresh account that is the difference between 48 requests and none.
  const scorable = repositories.filter((repository) => repository.last_indexed_at != null);

  const healthResults = useQueries({
    queries: scorable.map((repository) => ({
      queryKey: queryKeys.repositories.health(repository.id),
      queryFn: () => repositoriesApi.health(repository.id),
      meta: { silenceError: true },
    })),
  });

  const prLoading = pullRequestResults.some((result) => result.isLoading);
  const healthLoading = healthResults.some((result) => result.isLoading);

  /* ---- Aggregates ----------------------------------------------------- */

  // Summed from the list payload rather than from the fan-out, so the headline number is
  // right even while the rows are still loading -- and right for every repository, not
  // just the ones a request was made for.
  const openPullRequests = repositories.reduce(
    (sum, repository) => sum + (repository.open_pr_count ?? 0),
    0,
  );

  // Deliberately not memoised: `useQueries` rebuilds its result array on every render, so any
  // dependency list would either be a lie or a hash of timestamps. Flattening a dozen arrays
  // of twenty rows costs less than the bookkeeping.
  const openRows: PullRequest[] = pullRequestResults.flatMap((result) => result.data?.items ?? []);

  const scored = openRows.filter(
    (row): row is PullRequest & { risk_score: number } => typeof row.risk_score === "number",
  );
  const averageRisk =
    scored.length === 0
      ? null
      : scored.reduce((sum, row) => sum + row.risk_score, 0) / scored.length;

  const highRiskModules = healthResults.reduce(
    (sum, result) => sum + (result.data?.high_risk_modules?.length ?? 0),
    0,
  );

  const windowStart = Date.now() - FINDINGS_WINDOW_DAYS * 24 * 60 * 60 * 1000;
  const findingsThisWeek = openRows.reduce((sum, row) => {
    const updated = new Date(row.updated_at).getTime();
    return Number.isFinite(updated) && updated >= windowStart
      ? sum + (row.findings_count ?? 0)
      : sum;
  }, 0);

  const repositoryNames: Record<UUID, string> = {};
  for (const repository of repositories) {
    repositoryNames[repository.id] = repository.full_name;
  }

  // Keyed by id, not by position. healthResults is built from `scorable` (indexed
  // repositories only), so indexing it with a position in `repositories` would attach
  // one repository's hotspots to another the moment any repository is un-indexed.
  const healthByRepository = new Map<UUID, RepositoryHealth>();
  scorable.forEach((repository, index) => {
    const data = healthResults[index]?.data;
    if (data !== undefined) {
      healthByRepository.set(repository.id, data);
    }
  });

  const watchEntries: WatchEntry[] = repositories
    .flatMap((repository) =>
      (healthByRepository.get(repository.id)?.high_risk_modules ?? []).map((module) => ({
        repository,
        module,
      })),
    )
    .sort((left, right) => (right.module.risk_score ?? 0) - (left.module.risk_score ?? 0))
    .slice(0, WATCH_LIST_SIZE);

  const sampled = totalRepositories > repositories.length;

  /* ---- Guards --------------------------------------------------------- */

  if (repositoryListQuery.isLoading) {
    return (
      <div className="p-4 sm:p-6">
        <LoadingState variant="page" label="Loading your dashboard" />
      </div>
    );
  }

  if (repositoryListQuery.isError) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorState
          error={repositoryListQuery.error}
          title="The dashboard could not be loaded"
          description="Your repository list could not be read, so there is nothing to aggregate yet."
          onRetry={() => {
            void repositoryListQuery.refetch();
          }}
        />
      </div>
    );
  }

  const connectAction = (
    <Button asChild>
      <Link to="/repositories">
        <Plus className="size-4" aria-hidden="true" />
        Connect a repository
      </Link>
    </Button>
  );

  if (repositories.length === 0) {
    return (
      <div className="p-4 sm:p-6">
        <div className="mx-auto max-w-2xl space-y-4 py-8">
          <div className="space-y-1">
            <h1 className="text-lg font-semibold tracking-tight text-foreground">
              Welcome to CodeLens
            </h1>
            <p className="text-sm text-muted-foreground">
              CodeLens reviews pull requests on GitHub. This dashboard is where you come to
              investigate what it found.
            </p>
          </div>
          <EmptyState
            icon={FolderGit2}
            title="No repositories connected"
            description="Connect a repository and CodeLens indexes its dependency graph, then analyses every pull request that opens against it — bugs, dependency risk and missing tests, commented in place."
            action={connectAction}
          />
        </div>
      </div>
    );
  }

  /* ---- Page ----------------------------------------------------------- */

  const averageRiskLevel = averageRisk === null ? null : riskLevelFromScore(averageRisk);

  return (
    <div className="space-y-4 p-4 sm:p-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="min-w-0">
          <h1 className="text-base font-semibold tracking-tight text-foreground">Dashboard</h1>
          <p className="text-sm text-muted-foreground">
            Open work across{" "}
            {sampled
              ? `${formatNumber(repositories.length)} of ${formatNumber(totalRepositories)} connected repositories`
              : `${formatNumber(totalRepositories)} connected ${totalRepositories === 1 ? "repository" : "repositories"}`}
            .
          </p>
        </div>
        {connectAction}
      </header>

      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-5">
        <StatCard
          label="Repositories"
          value={formatNumber(totalRepositories)}
          caption={
            sampled
              ? `First ${formatNumber(repositories.length)} aggregated below`
              : "All connected"
          }
          icon={FolderGit2}
          hint="Repositories connected to CodeLens. The tiles beside this one are composed from the first page of that list."
        />
        <StatCard
          label="Open pull requests"
          value={prLoading ? <PendingFigure /> : formatNumber(openPullRequests)}
          caption={`${formatNumber(scored.length)} with a risk score`}
          icon={GitPullRequest}
          hint="Pull requests GitHub reports as open, summed across the sampled repositories."
        />
        <StatCard
          label="Average risk"
          value={prLoading ? <PendingFigure /> : formatNumber(averageRisk, 0)}
          caption={
            averageRiskLevel === null ? "Nothing analysed yet" : RISK_COLORS[averageRiskLevel].label
          }
          icon={ShieldAlert}
          hint="Mean risk score of the open pull requests that have been analysed. Higher is worse."
        />
        <StatCard
          label="High-risk modules"
          value={healthLoading ? <PendingFigure /> : formatNumber(highRiskModules)}
          caption="Flagged across repositories"
          icon={AlertTriangle}
          hint="Modules the repository health scorecards flag for complexity, churn and centrality."
        />
        <StatCard
          label="Findings this week"
          value={prLoading ? <PendingFigure /> : formatNumber(findingsThisWeek)}
          caption={`Last ${formatNumber(FINDINGS_WINDOW_DAYS)} days`}
          icon={Bug}
          hint="Findings on open pull requests whose analysis landed in the last seven days."
        />
      </div>

      <div className="grid gap-4 xl:grid-cols-3">
        <RecentPullRequests
          className="xl:col-span-2"
          pullRequests={openRows}
          isLoading={prLoading}
          title="Recently analysed pull requests"
          description="Open pull requests across your repositories, most recently updated first."
          limit={RECENT_PR_COUNT}
          order="recent"
          showRepository
          repositoryNames={repositoryNames}
          viewAllTo="/repositories"
          viewAllLabel="All repositories"
          emptyTitle="No open pull requests"
          emptyDescription="Nothing is waiting for review in the repositories sampled here. CodeLens analyses the next one automatically."
        />
        <WatchList entries={watchEntries} isLoading={healthLoading} />
      </div>

      {sampled ? (
        <p className="text-xs text-muted-foreground">
          Aggregated across the first {formatNumber(repositories.length)} of{" "}
          {formatNumber(totalRepositories)} repositories, ordered by name. Open a repository for its
          own, complete figures.
        </p>
      ) : null}
    </div>
  );
}
