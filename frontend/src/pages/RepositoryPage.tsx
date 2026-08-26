/**
 * The repository overview — spec section 43.
 *
 * ```
 * Health Score       82
 * Risk Score         31
 * Hotspots           14
 * Open PRs            7
 * ```
 *
 * Those four numbers are the scan layer and they sit at the top, unadorned. Everything below
 * them exists to answer the question they raise: *why*. The breakdown says which of the four
 * signals is dragging, the trend says whether it is getting worse, the pull-request table
 * says what is arriving next, and the hotspot pair says which files to open first.
 *
 * ## What this page does not render
 *
 * The repository's identity — name, visibility, indexed commit and its age, and the tab strip
 * — belongs to `RepositoryNav`, which `AppShell` already mounts above every
 * `/repositories/:repoId/*` route. Repeating it here would push the actual content below the
 * fold on a laptop.
 *
 * ## Analyze
 *
 * `POST /repositories/{id}/analyze` is idempotent by design: an already-indexed commit gets
 * its existing job back rather than doing the work twice. That is right for a first index and
 * wrong for a person clicking a button that says "Re-analyze", who would watch a completed
 * job replay instantly. So a repository that has never been indexed is analysed plainly, and
 * an explicit re-analysis passes `force: true`. Either way the returned job id goes straight
 * to {@link AnalysisProgress}, and a job already running when the page loads is picked up
 * from `GET /repositories/{id}/jobs` so a reload never loses sight of it.
 */

import { GitPullRequest, Gauge, Flame, Play, RefreshCw, ShieldAlert } from "lucide-react";
import * as React from "react";
import { useParams } from "react-router-dom";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { LoadingState } from "@/components/common/LoadingState";
import { StatCard } from "@/components/common/StatCard";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Button } from "@/components/ui/button";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { HealthBreakdown } from "@/features/health/HealthBreakdown";
import { HealthScoreCard } from "@/features/health/HealthScoreCard";
import { HotspotScatter } from "@/features/health/HotspotScatter";
import { HotspotTable } from "@/features/health/HotspotTable";
import { LanguageBreakdown } from "@/features/health/LanguageBreakdown";
import { RiskTrendChart } from "@/features/health/RiskTrendChart";
import { AnalysisProgress } from "@/features/repositories/AnalysisProgress";
import { RecentPullRequests } from "@/features/repositories/RecentPullRequests";
import { usePullRequestList } from "@/hooks/usePullRequests";
import {
  useAnalyzeRepository,
  useHotspots,
  useRepository,
  useRepositoryHealth,
  useRepositoryJobs,
} from "@/hooks/useRepositories";
import { isTerminalJobStatus, RISK_COLORS } from "@/lib/constants";
import { formatNumber } from "@/lib/format";
import { riskLevelFromScore } from "@/lib/risk";
import type { UUID } from "@/types";

/** Hotspots requested for the table and the quadrant chart. The API caps this at 200. */
const HOTSPOT_LIMIT = 60;

/** Pull requests shown in the overview's table. */
const RECENT_PR_COUNT = 5;

/** Verdict word under the health figure, so "72" reads as something. */
function healthBand(score: number | undefined): string {
  if (score === undefined) {
    return "Not scored";
  }
  if (score >= 80) {
    return "Healthy";
  }
  if (score >= 60) {
    return "Watch";
  }
  if (score >= 40) {
    return "Needs attention";
  }
  return "At risk";
}

export default function RepositoryPage(): React.JSX.Element {
  const { repoId } = useParams<{ repoId: string }>();
  const repositoryId: UUID | undefined = repoId;

  /* ---- Reads ---------------------------------------------------------- */

  const repositoryQuery = useRepository(repositoryId, { staleTime: 15_000 });
  const healthQuery = useRepositoryHealth(repositoryId);
  const hotspotQuery = useHotspots(repositoryId, { limit: HOTSPOT_LIMIT });
  const pullRequestQuery = usePullRequestList(
    repositoryId,
    { page: 1, page_size: RECENT_PR_COUNT },
    { pollWhileAnalyzing: true },
  );
  const jobsQuery = useRepositoryJobs(
    repositoryId,
    { job_type: "repository_index", page: 1, page_size: 5 },
    { pollWhileActive: true },
  );

  /* ---- Analyze -------------------------------------------------------- */

  const [startedJobId, setStartedJobId] = React.useState<UUID | null>(null);
  const [dismissedJobId, setDismissedJobId] = React.useState<UUID | null>(null);

  const analyze = useAnalyzeRepository({
    onSuccess: (job) => {
      setStartedJobId(job.id);
      setDismissedJobId(null);
    },
  });

  const runningJob = jobsQuery.data?.items?.find((job) => !isTerminalJobStatus(job.status));
  const followedJobId = startedJobId ?? runningJob?.id;
  const visibleJobId = followedJobId === dismissedJobId ? undefined : followedJobId;

  const repository = repositoryQuery.data;
  const health = healthQuery.data;
  // Both fields are optional *and* nullable, so a loose comparison is the only one that
  // covers "absent" and "explicitly null" at once.
  const indexed =
    repository !== undefined &&
    (repository.last_indexed_at != null || repository.latest_version != null);

  const isAnalysing = runningJob !== undefined || analyze.isPending;

  const startAnalysis = React.useCallback(() => {
    if (repositoryId === undefined) {
      return;
    }
    // `force` only for an explicit re-run: without it an already-indexed commit answers with
    // the previous job, which would look like the button did nothing.
    analyze.mutate(indexed ? { repositoryId, body: { force: true } } : { repositoryId });
  }, [analyze, indexed, repositoryId]);

  /* ---- Guards --------------------------------------------------------- */

  if (repositoryId === undefined) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorState
          title="No repository in the address"
          description="This view needs a repository id in the URL."
        />
      </div>
    );
  }

  if (repositoryQuery.isLoading) {
    return (
      <div className="p-4 sm:p-6">
        <LoadingState variant="page" label="Loading repository overview" />
      </div>
    );
  }

  if (repositoryQuery.isError) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorState
          error={repositoryQuery.error}
          title="This repository could not be loaded"
          onRetry={() => {
            void repositoryQuery.refetch();
          }}
        />
      </div>
    );
  }

  /* ---- Page ----------------------------------------------------------- */

  const riskLevel = riskLevelFromScore(health?.risk_score);
  const hotspotCount = health?.hotspot_count ?? hotspotQuery.data?.length;
  const trackedPullRequests = pullRequestQuery.data?.total;

  const analyzeButton = (
    <Button onClick={startAnalysis} loading={analyze.isPending} disabled={isAnalysing}>
      {indexed ? (
        <RefreshCw className="size-4" aria-hidden="true" />
      ) : (
        <Play className="size-4" aria-hidden="true" />
      )}
      {indexed ? "Re-analyze" : "Analyze"}
    </Button>
  );

  return (
    <div className="space-y-4 p-4 sm:p-6">
      {/* Header ---------------------------------------------------------- */}
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="min-w-0">
          <h1 className="text-base font-semibold tracking-tight text-foreground">Overview</h1>
          <p className="text-sm text-muted-foreground">
            {indexed
              ? "Health, risk and hotspots for the latest indexed commit."
              : "Nothing has been indexed yet — run an analysis to populate this page."}
          </p>
        </div>
        {isAnalysing ? (
          <SimpleTooltip label="An index of this repository is already running." side="left">
            <span>{analyzeButton}</span>
          </SimpleTooltip>
        ) : (
          analyzeButton
        )}
      </header>

      {/* Live job -------------------------------------------------------- */}
      {visibleJobId === undefined ? null : (
        <AnalysisProgress
          jobId={visibleJobId}
          repositoryId={repositoryId}
          title="Repository index"
          onDismiss={() => {
            setDismissedJobId(visibleJobId);
          }}
        />
      )}

      {!indexed && visibleJobId === undefined ? (
        <EmptyState
          icon={Gauge}
          title="This repository has never been indexed"
          description="CodeLens needs one pass over the default branch to build the dependency graph, the symbol index and the metrics every other view reads from. It runs in the background."
          action={analyzeButton}
        />
      ) : (
        <>
          {/* Stats ------------------------------------------------------- */}
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            <StatCard
              label="Health score"
              value={formatNumber(health?.health_score, 0)}
              caption={healthBand(health?.health_score)}
              icon={Gauge}
              hint="Aggregate of complexity, security and test signals across the latest index. Higher is better."
            />
            <StatCard
              label="Risk score"
              value={formatNumber(health?.risk_score, 0)}
              caption={RISK_COLORS[riskLevel].label}
              icon={ShieldAlert}
              hint="How risky changes to this repository currently are. Higher is worse."
            />
            <StatCard
              label="Hotspots"
              value={formatNumber(hotspotCount)}
              caption="Complex, high-churn files"
              icon={Flame}
              hint="Files combining high complexity, heavy churn and a wide dependent set."
            />
            <StatCard
              label="Open pull requests"
              value={formatNumber(repository?.open_pr_count ?? 0)}
              caption={
                trackedPullRequests === undefined
                  ? undefined
                  : `${formatNumber(trackedPullRequests)} tracked in total`
              }
              icon={GitPullRequest}
              hint="Pull requests GitHub currently reports as open on this repository."
            />
          </div>

          {/* Scorecard band --------------------------------------------- */}
          <div className="grid gap-4 lg:grid-cols-3">
            <HealthScoreCard
              health={health}
              isLoading={healthQuery.isLoading}
              error={healthQuery.error}
              onRetry={() => {
                void healthQuery.refetch();
              }}
            />
            <HealthBreakdown
              health={health}
              isLoading={healthQuery.isLoading}
              error={healthQuery.error}
              onRetry={() => {
                void healthQuery.refetch();
              }}
            />
            <LanguageBreakdown
              languages={repository?.stats?.languages}
              isLoading={repositoryQuery.isLoading}
            />
          </div>

          {/* Trend ------------------------------------------------------- */}
          <RiskTrendChart
            trend={health?.trend}
            isLoading={healthQuery.isLoading}
            error={healthQuery.error}
            onRetry={() => {
              void healthQuery.refetch();
            }}
          />

          {/* Pull requests ---------------------------------------------- */}
          <RecentPullRequests
            pullRequests={pullRequestQuery.data?.items}
            isLoading={pullRequestQuery.isLoading}
            error={pullRequestQuery.error}
            onRetry={() => {
              void pullRequestQuery.refetch();
            }}
            description="Newest first, with the risk score from the most recent analysis."
            limit={RECENT_PR_COUNT}
            viewAllTo={repositorySectionPath(repositoryId, "pulls")}
            emptyTitle="No pull requests tracked yet"
            emptyDescription="CodeLens picks a pull request up from the GitHub webhook the moment it is opened or updated."
          />

          {/* Hotspots ---------------------------------------------------- */}
          <div className="grid gap-4 xl:grid-cols-5">
            <HotspotScatter
              hotspots={hotspotQuery.data}
              isLoading={hotspotQuery.isLoading}
              error={hotspotQuery.error}
              onRetry={() => {
                void hotspotQuery.refetch();
              }}
              className="xl:col-span-2"
            />
            <HotspotTable
              hotspots={hotspotQuery.data}
              isLoading={hotspotQuery.isLoading}
              error={hotspotQuery.error}
              onRetry={() => {
                void hotspotQuery.refetch();
              }}
              repositoryId={repositoryId}
              className="xl:col-span-3"
            />
          </div>
        </>
      )}
    </div>
  );
}
