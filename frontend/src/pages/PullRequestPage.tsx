/**
 * `/repositories/:repoId/pulls/:prId` — the deepest screen in the product.
 *
 * The layout is the one from the requirements' section 44: the pull request's identity across
 * the top, then two columns. The left column is the argument — the narrative summary, the
 * findings, the diff. The right column is the evidence — the risk decomposition, the blast
 * radius, the impact graph, the test gap. A reviewer reads left to decide and right to check.
 *
 * ## Two requests, and why not one
 *
 * `GET /pull-requests/{id}` already carries `latest_analysis`, `findings` and `changed_files`,
 * so the page renders complete from a single request. The second request —
 * `GET /pull-requests/{id}/findings?min_confidence=0` — exists for one reason: the detail
 * payload's `findings` are the *published* ones, and the point of this dashboard is to also
 * show what the ADR-0009 filter withheld. `min_confidence: 0` disables the default 0.7 floor,
 * so this is the only call in the app that sees the whole candidate set. It fails soft: if it
 * errors, the page falls back to the detail payload's findings and simply shows fewer.
 *
 * ## Following a re-analysis
 *
 * "Re-analyze" queues a job and answers 202; nothing is awaited over HTTP. The returned job id
 * goes to `useJobPolling`, which streams progress over SSE and falls back to polling, and whose
 * `onTerminal` invalidates this pull request so the finished analysis arrives without a reload.
 * `force: true` is deliberate — see `PullRequestHeader`.
 */

import { AlertTriangle } from "lucide-react";
import * as React from "react";
import { useNavigate, useParams } from "react-router-dom";

import { ErrorState } from "@/components/common/ErrorState";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { AnalysisSummary } from "@/features/pull-requests/AnalysisSummary";
import { BlastRadiusCard } from "@/features/pull-requests/BlastRadiusCard";
import { ChangedFilesList } from "@/features/pull-requests/ChangedFilesList";
import { wasPostedToGitHub } from "@/features/pull-requests/FindingCard";
import { FindingsList } from "@/features/pull-requests/FindingsList";
import { PullRequestHeader } from "@/features/pull-requests/PullRequestHeader";
import { RiskBreakdownCard } from "@/features/pull-requests/RiskBreakdownCard";
import { SuggestedTests } from "@/features/pull-requests/SuggestedTests";
import { useJobPolling } from "@/hooks/useJobPolling";
import {
  useAnalyzePullRequest,
  usePullRequest,
  usePullRequestFindings,
} from "@/hooks/usePullRequests";
import { formatNumber } from "@/lib/format";
import type { ChangedFile, Finding, FindingListParams, UUID } from "@/types";

/**
 * The impact graph is the only thing on this page that needs `@xyflow/react`.
 *
 * `vite.config.ts` splits that library into its own `vendor-graph` chunk, and the router loads
 * this page eagerly because "what is risky about this pull request?" is the question the
 * dashboard is usually opened for. A static import would drag the whole graph renderer into
 * that eager path for a 280px preview, so it is lazy: the page paints, the card fills in.
 */
const ImpactGraphPreview = React.lazy(
  () => import("@/features/pull-requests/ImpactGraphPreview"),
);

/** Every finding, published and suppressed — the 0.7 floor is off on purpose. */
const ALL_FINDINGS: FindingListParams = { min_confidence: 0 };

/* Module-level empty fallbacks. A fresh `[]` per render would invalidate every downstream
   `useMemo` keyed on these arrays on renders where nothing actually changed. */
const NO_FINDINGS: readonly Finding[] = [];
const NO_FILES: readonly ChangedFile[] = [];

/** Placeholder with the card's geometry, so the lazy graph does not shift the column. */
function GraphPlaceholder(): React.JSX.Element {
  return (
    <div className="rounded-lg border border-border bg-card p-4">
      <Skeleton className="mb-3 h-4 w-32" />
      <Skeleton className="h-[280px] w-full rounded-md" />
    </div>
  );
}

export default function PullRequestPage(): React.JSX.Element {
  const { repoId, prId } = useParams<{ repoId: string; prId: string }>();
  const repositoryId = repoId as UUID | undefined;
  const pullRequestId = prId as UUID | undefined;
  const navigate = useNavigate();

  const detailQuery = usePullRequest(pullRequestId);
  const findingsQuery = usePullRequestFindings(pullRequestId, ALL_FINDINGS);

  /* The job this page queued, if any. Local state rather than derived from the PR: the analysis
     that matters to the progress line is the one this reader started. */
  const [jobId, setJobId] = React.useState<UUID | null>(null);

  const analyze = useAnalyzePullRequest({
    successMessage: "Re-analysis queued.",
    onSuccess: (job) => {
      setJobId(job.id);
    },
  });

  const jobPolling = useJobPolling(jobId ?? undefined, {
    repositoryId,
    pullRequestId,
    onTerminal: () => {
      setJobId(null);
    },
  });

  const handleReanalyze = React.useCallback(() => {
    if (pullRequestId === undefined) {
      return;
    }
    analyze.mutate({
      pullRequestId,
      repositoryId,
      // Without `force` an already-analysed head returns its existing job and nothing reruns.
      body: { force: true },
    });
  }, [analyze, pullRequestId, repositoryId]);

  const pullRequest = detailQuery.data;
  const analysis = pullRequest?.latest_analysis ?? null;

  /* The full candidate set when the second request succeeded, the published subset when it did
     not. Never both, and never silently empty. */
  const findings = findingsQuery.data ?? pullRequest?.findings ?? NO_FINDINGS;
  const findingsAreComplete = findingsQuery.data !== undefined;

  /* The test-gap card takes only what actually reached GitHub. A suggestion attached to a
     finding the filter withheld is a suggestion built on a claim we chose not to make, and
     repeating it here would smuggle the noise back in through a different card. */
  const postedFindings = React.useMemo(
    () => findings.filter((candidate) => wasPostedToGitHub(candidate)),
    [findings],
  );

  /** Live progress line for the header while a queued job is running. */
  const jobStatus = React.useMemo(() => {
    if (jobId === null || jobPolling.stage === null) {
      return undefined;
    }
    return `${jobPolling.stage.label} · ${formatNumber(jobPolling.progress, 0)}%`;
  }, [jobId, jobPolling.stage, jobPolling.progress]);

  /* ---- Whole-page failure states ------------------------------------- */

  if (repositoryId === undefined || pullRequestId === undefined) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorState
          title="No pull request selected"
          description="This URL is missing the repository or pull-request id."
          action={
            <Button
              variant="outline"
              onClick={() => {
                void navigate("/repositories");
              }}
            >
              Back to repositories
            </Button>
          }
        />
      </div>
    );
  }

  if (detailQuery.isError) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorState
          error={detailQuery.error}
          onRetry={() => {
            void detailQuery.refetch();
          }}
          description="This pull request could not be loaded."
          action={
            <Button
              variant="outline"
              onClick={() => {
                void navigate(repositorySectionPath(repositoryId, "pulls"));
              }}
            >
              All pull requests
            </Button>
          }
        />
      </div>
    );
  }

  if (detailQuery.isLoading || pullRequest === undefined) {
    return (
      <div className="space-y-6 p-4 sm:p-6" aria-busy="true">
        <span className="sr-only" role="status">
          Loading pull request…
        </span>
        <div className="space-y-3">
          <Skeleton className="h-3 w-28" />
          <Skeleton className="h-7 w-2/3" />
          <Skeleton className="h-4 w-1/2" />
        </div>
        <div className="grid gap-5 xl:grid-cols-3">
          <div className="space-y-5 xl:col-span-2">
            <Skeleton className="h-56 rounded-lg" />
            <Skeleton className="h-96 rounded-lg" />
          </div>
          <div className="space-y-5">
            <Skeleton className="h-80 rounded-lg" />
            <Skeleton className="h-64 rounded-lg" />
          </div>
        </div>
      </div>
    );
  }

  /* ---- The page ------------------------------------------------------ */

  const changedFiles = pullRequest.changed_files ?? NO_FILES;

  return (
    <div className="flex flex-col gap-5 p-4 sm:p-6">
      <PullRequestHeader
        pullRequest={pullRequest}
        repositoryId={repositoryId}
        onReanalyze={handleReanalyze}
        isReanalyzing={analyze.isPending}
        jobStatus={jobStatus}
      />

      {/* A failed re-analysis is worth interrupting for: the page below it is stale. */}
      {jobPolling.job?.status === "failed" || jobPolling.job?.status === "dead_letter" ? (
        <Alert variant="destructive">
          <AlertTriangle className="size-4" aria-hidden="true" />
          <AlertTitle>The re-analysis failed</AlertTitle>
          <AlertDescription>
            {jobPolling.job.error == null || jobPolling.job.error === ""
              ? "The worker stopped before publishing a result. Everything below is from the previous run."
              : jobPolling.job.error}
          </AlertDescription>
        </Alert>
      ) : null}

      <div className="grid items-start gap-5 xl:grid-cols-3">
        {/* Left — the argument ---------------------------------------- */}
        <div className="flex flex-col gap-5 xl:col-span-2">
          <AnalysisSummary
            analysis={analysis}
            onAnalyze={handleReanalyze}
            isAnalyzing={analyze.isPending}
          />

          <FindingsList
            findings={findings}
            repositoryId={repositoryId}
            pullRequestHtmlUrl={pullRequest.html_url}
            isLoading={findingsQuery.isLoading && pullRequest.findings === undefined}
            notice={
              findingsAreComplete || findingsQuery.isLoading ? null : (
                <p className="rounded-md border border-risk-medium/30 bg-risk-medium/10 p-2.5 text-xs text-risk-medium">
                  Showing only the findings that were posted to GitHub. The request for the
                  withheld ones failed, so the &ldquo;Not posted&rdquo; section is unavailable.
                </p>
              )
            }
          />

          <ChangedFilesList
            files={changedFiles}
            repositoryId={repositoryId}
            totalAdditions={pullRequest.additions}
            totalDeletions={pullRequest.deletions}
          />
        </div>

        {/* Right — the evidence -------------------------------------- */}
        <div className="flex flex-col gap-5">
          <RiskBreakdownCard analysis={analysis} />

          <BlastRadiusCard analysis={analysis} repositoryId={repositoryId} />

          <React.Suspense fallback={<GraphPlaceholder />}>
            <ImpactGraphPreview
              graph={analysis?.impact_graph}
              repositoryId={repositoryId}
            />
          </React.Suspense>

          <SuggestedTests signals={analysis?.signals} findings={postedFindings} />
        </div>
      </div>
    </div>
  );
}
