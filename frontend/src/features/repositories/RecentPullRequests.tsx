/**
 * The recent-pull-request table, shared by the dashboard and the repository overview.
 *
 * Spec section 43 asks for exactly this and nothing more:
 *
 * ```
 * #142   HIGH       76
 * #141   LOW        22
 * #140   MEDIUM     48
 * ```
 *
 * The columns beyond those three exist because the row is a *decision*, and the number on
 * its own does not support one: `findings_count` says whether the score came with anything
 * to read, the diff size says how long that will take, and the timestamp says whether the
 * score still describes the current head.
 *
 * ## One component, two callers
 *
 * The dashboard shows pull requests from many repositories and the repository overview shows
 * one repository's, so `showRepository` adds the owning-repository column and
 * `repositoryNames` resolves the ids to `owner/name`. Everything else is identical, which is
 * the point: a HIGH 76 must look the same wherever it is read.
 *
 * The API denormalises `risk_score`, `risk_level`, `analysis_status` and `findings_count`
 * onto the row, so this table costs one request per repository and never one per row.
 */

import { ArrowRight, FileDiff, GitPullRequest, Loader2 } from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { RiskBadge } from "@/components/common/RiskBadge";
import { TimeAgo } from "@/components/common/TimeAgo";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatNumber, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { PullRequest, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Ordering                                                                   */
/* -------------------------------------------------------------------------- */

/**
 * How the rows are ordered.
 *
 * - `"recent"` — newest `updated_at` first. The row is touched when an analysis lands, so
 *   this is the closest thing the API offers to "most recently analysed".
 * - `"risk"` — highest `risk_score` first; unscored rows sink to the bottom.
 * - `"none"` — exactly the order given, for a caller that has already sorted.
 */
export type PullRequestOrder = "recent" | "risk" | "none";

function timestamp(pullRequest: PullRequest): number {
  const value = new Date(pullRequest.updated_at).getTime();
  return Number.isFinite(value) ? value : 0;
}

function orderRows(rows: readonly PullRequest[], order: PullRequestOrder): PullRequest[] {
  if (order === "none") {
    return [...rows];
  }
  const sorted = [...rows];
  if (order === "risk") {
    sorted.sort((left, right) => {
      const leftScore = left.risk_score ?? -1;
      const rightScore = right.risk_score ?? -1;
      return rightScore === leftScore ? timestamp(right) - timestamp(left) : rightScore - leftScore;
    });
    return sorted;
  }
  sorted.sort((left, right) => timestamp(right) - timestamp(left));
  return sorted;
}

/** Path to one pull request's detail view. */
function pullRequestPath(pullRequest: PullRequest): string {
  return `${repositorySectionPath(pullRequest.repository_id, "pulls")}/${pullRequest.id}`;
}

/* -------------------------------------------------------------------------- */
/* Row pieces                                                                 */
/* -------------------------------------------------------------------------- */

/**
 * The risk cell.
 *
 * An analysis that is still running is *not* low risk, and `RiskBadge` already refuses to
 * imply that — but "Not scored" beside a spinning job reads as a failure, so an in-flight
 * analysis says so instead.
 */
function RiskCell({ pullRequest }: { pullRequest: PullRequest }): React.JSX.Element {
  const status = pullRequest.analysis_status;

  if (status === "pending" || status === "running") {
    return (
      <Badge variant="outline" className="gap-1 text-muted-foreground">
        <Loader2 className="size-3 animate-spin" aria-hidden="true" />
        {status === "pending" ? "Queued" : "Analysing"}
      </Badge>
    );
  }

  if (status === "failed") {
    return (
      <SimpleTooltip label="The last analysis of this pull request failed." side="top">
        <Badge variant="destructive">Failed</Badge>
      </SimpleTooltip>
    );
  }

  return (
    <RiskBadge
      level={pullRequest.risk_level}
      score={pullRequest.risk_score}
      showDot
      unscoredLabel="Not analysed"
    />
  );
}

/** Additions/deletions, in the diff colours used everywhere else. */
function DiffCell({ pullRequest }: { pullRequest: PullRequest }): React.JSX.Element {
  const additions = pullRequest.additions ?? 0;
  const deletions = pullRequest.deletions ?? 0;
  const files = pullRequest.changed_files ?? 0;

  return (
    <SimpleTooltip
      label={`${formatNumber(files)} ${files === 1 ? "file" : "files"} changed, +${formatNumber(additions)} −${formatNumber(deletions)}`}
      side="top"
    >
      <span className="inline-flex items-center gap-1.5 font-mono text-xs tabular-nums">
        <FileDiff className="size-3 text-muted-foreground" aria-hidden="true" />
        <span className="text-added">+{formatNumber(additions)}</span>
        <span className="text-removed">&minus;{formatNumber(deletions)}</span>
      </span>
    </SimpleTooltip>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

export interface RecentPullRequestsProps {
  /** The rows. `undefined` while the first request is in flight. */
  pullRequests: PullRequest[] | undefined;
  /** The request is in flight and nothing is cached yet. */
  isLoading?: boolean;
  /** Why the pull requests could not be read, if they could not. */
  error?: unknown;
  /** Re-read the list. */
  onRetry?: () => void;
  /** Card heading. Default `"Recent pull requests"`. */
  title?: string;
  /** Line under the heading. */
  description?: React.ReactNode;
  /** Maximum rows rendered. `0` renders everything. Default `5`. */
  limit?: number;
  /** Row order. Default `"recent"`. */
  order?: PullRequestOrder;
  /** Add the owning-repository column — for a list spanning repositories. */
  showRepository?: boolean;
  /** `repository_id` → `owner/name`, used by `showRepository`. */
  repositoryNames?: Readonly<Record<UUID, string>>;
  /** Destination of the trailing "View all" link. Omit to hide it. */
  viewAllTo?: string;
  /** Text of the "View all" link. Default `"All pull requests"`. */
  viewAllLabel?: string;
  /** Heading of the empty state. */
  emptyTitle?: string;
  /** Body of the empty state. */
  emptyDescription?: React.ReactNode;
  /** Action offered by the empty state, e.g. a "Connect a repository" button. */
  emptyAction?: React.ReactNode;
  className?: string;
}

export function RecentPullRequests({
  pullRequests,
  isLoading = false,
  error,
  onRetry,
  title = "Recent pull requests",
  description,
  limit = 5,
  order = "recent",
  showRepository = false,
  repositoryNames,
  viewAllTo,
  viewAllLabel = "All pull requests",
  emptyTitle = "No pull requests yet",
  emptyDescription = "CodeLens analyses a pull request the moment GitHub announces it. Open one, or re-run an analysis from its page.",
  emptyAction,
  className,
}: RecentPullRequestsProps): React.JSX.Element {
  const ordered = React.useMemo(() => orderRows(pullRequests ?? [], order), [pullRequests, order]);
  const rows = limit > 0 ? ordered.slice(0, limit) : ordered;

  return (
    <Card className={cn("flex flex-col", className)}>
      <CardHeader className="flex-row items-start justify-between gap-4 space-y-0 pb-2">
        <div className="min-w-0 space-y-1">
          <CardTitle className="text-sm">{title}</CardTitle>
          {description === undefined ? null : <CardDescription>{description}</CardDescription>}
        </div>
        {viewAllTo === undefined ? null : (
          <Button asChild variant="ghost" size="sm" className="shrink-0">
            <Link to={viewAllTo}>
              {viewAllLabel}
              <ArrowRight className="size-3.5" aria-hidden="true" />
            </Link>
          </Button>
        )}
      </CardHeader>

      <CardContent className="flex-1">
        {error !== undefined && error !== null ? (
          <ErrorState error={error} size="sm" title="Pull requests unavailable" onRetry={onRetry} />
        ) : isLoading ? (
          <div className="space-y-2" role="status" aria-label="Loading pull requests">
            <Skeleton className="h-8 w-full" />
            {Array.from(
              { length: Math.max(3, Math.min(limit === 0 ? 5 : limit, 8)) },
              (_unused, index) => (
                <Skeleton key={index} className="h-10 w-full" />
              ),
            )}
          </div>
        ) : rows.length === 0 ? (
          <EmptyState
            icon={GitPullRequest}
            size="sm"
            bordered={false}
            title={emptyTitle}
            description={emptyDescription}
            action={emptyAction}
          />
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-16">PR</TableHead>
                <TableHead>Title</TableHead>
                {showRepository ? <TableHead className="w-48">Repository</TableHead> : null}
                <TableHead className="w-32">Risk</TableHead>
                <TableHead className="w-28">Findings</TableHead>
                <TableHead className="w-32 text-right">Updated</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((pullRequest) => {
                const repositoryName =
                  repositoryNames === undefined
                    ? undefined
                    : repositoryNames[pullRequest.repository_id];
                const findings = pullRequest.findings_count ?? 0;

                return (
                  <TableRow key={pullRequest.id}>
                    <TableCell className="font-mono text-xs tabular-nums text-muted-foreground">
                      <Link
                        to={pullRequestPath(pullRequest)}
                        className="rounded-sm underline-offset-4 hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                      >
                        #{formatNumber(pullRequest.number)}
                      </Link>
                    </TableCell>

                    <TableCell className="max-w-0">
                      <div className="flex min-w-0 flex-col gap-0.5">
                        <SimpleTooltip label={pullRequest.title} side="top" align="start">
                          <Link
                            to={pullRequestPath(pullRequest)}
                            className="truncate rounded-sm text-sm font-medium text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                          >
                            {truncateMiddle(pullRequest.title, 72)}
                          </Link>
                        </SimpleTooltip>
                        <span className="flex min-w-0 items-center gap-2 text-xs text-muted-foreground">
                          {pullRequest.is_draft === true ? (
                            <Badge variant="secondary" className="px-1 py-0 text-[10px]">
                              Draft
                            </Badge>
                          ) : null}
                          <span className="truncate">
                            {pullRequest.author_login ?? "unknown author"}
                          </span>
                          <DiffCell pullRequest={pullRequest} />
                        </span>
                      </div>
                    </TableCell>

                    {showRepository ? (
                      <TableCell className="max-w-0">
                        <Link
                          to={repositorySectionPath(pullRequest.repository_id, "")}
                          className="block truncate rounded-sm font-mono text-xs text-muted-foreground underline-offset-4 hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          {repositoryName ?? "Repository"}
                        </Link>
                      </TableCell>
                    ) : null}

                    <TableCell>
                      <RiskCell pullRequest={pullRequest} />
                    </TableCell>

                    <TableCell className="font-mono text-xs tabular-nums">
                      {findings === 0 ? (
                        <span className="text-muted-foreground">&mdash;</span>
                      ) : (
                        <Link
                          to={pullRequestPath(pullRequest)}
                          className="rounded-sm text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          {formatNumber(findings)}
                          <span className="sr-only"> findings</span>
                        </Link>
                      )}
                    </TableCell>

                    <TableCell className="text-right text-xs text-muted-foreground">
                      <TimeAgo value={pullRequest.updated_at} />
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        )}

        {rows.length > 0 && ordered.length > rows.length ? (
          <p className="mt-3 text-xs text-muted-foreground">
            Showing {formatNumber(rows.length)} of {formatNumber(ordered.length)} pull requests.
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}

export default RecentPullRequests;
