/* eslint-disable react-refresh/only-export-components -- `pullRequestPath` is exported beside the table because it is the same contract seen from the outside: every surface that links to a pull request builds the URL with it, and it belongs with the component that owns the column those links live in. */
/**
 * The pull-request list, as a dense table.
 *
 * ## Why the row is not a button
 *
 * A whole-row `onClick` is tempting at this density, and it is the wrong control: a table
 * row cannot be focused, cannot be middle-clicked into a new tab, and cannot be copied as a
 * link. So the number and the title are real `<Link>`s — one tab stop each, both landing on
 * the same PR — and the row only supplies the hover tint. This is what GitHub does, for the
 * same reasons.
 *
 * ## Everything on a row is already on the row
 *
 * `risk_score`, `risk_level`, `analysis_status`, `findings_count` and `changed_files` are
 * denormalised onto {@link PullRequest} from the newest analysis, so this table renders a
 * page of PRs from exactly one request. They stay `null`/`0` while no analysis exists, which
 * is a real state and reads as "not analysed", never as "low risk".
 */

import {
  GitMerge,
  GitPullRequest,
  GitPullRequestClosed,
  Inbox,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { ErrorState } from "@/components/common/ErrorState";
import { RiskBadge } from "@/components/common/RiskBadge";
import { TimeAgo } from "@/components/common/TimeAgo";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import {
  Table,
  TableBody,
  TableCell,
  TableEmpty,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { PULL_REQUEST_STATUS_LABELS, type PullRequestStatusValue } from "@/lib/constants";
import { formatNumber, formatSha, truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { PullRequest, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Shared route contract                                                      */
/* -------------------------------------------------------------------------- */

/**
 * Route of one pull request's detail page.
 *
 * **Shared contract.** `/repositories/:repoId/pulls/:prId`, matching the route table in
 * `app/router.tsx`. Import this rather than interpolating the path again.
 */
export const pullRequestPath = (repositoryId: UUID, pullRequestId: UUID): string =>
  `${repositorySectionPath(repositoryId, "pulls")}/${pullRequestId}`;

/* -------------------------------------------------------------------------- */
/* Status presentation                                                        */
/* -------------------------------------------------------------------------- */

interface StatusStyle {
  readonly icon: LucideIcon;
  readonly badge: string;
}

/**
 * GitHub's own status vocabulary, on this project's tokens: open is the "low risk" green,
 * merged the violet chart accent, closed the destructive red. A reviewer arrives here from
 * the PR itself, so the two surfaces must not disagree about what colour "merged" is.
 */
const STATUS_STYLES: Record<PullRequestStatusValue, StatusStyle> = {
  open: { icon: GitPullRequest, badge: "border-risk-low/30 bg-risk-low/10 text-risk-low" },
  merged: { icon: GitMerge, badge: "border-chart-4/30 bg-chart-4/10 text-chart-4" },
  closed: {
    icon: GitPullRequestClosed,
    badge: "border-destructive/30 bg-destructive/10 text-destructive",
  },
};

function statusStyle(status: string | undefined): StatusStyle {
  return STATUS_STYLES[(status ?? "open") as PullRequestStatusValue] ?? STATUS_STYLES.open;
}

function statusLabel(status: string | undefined): string {
  return (
    PULL_REQUEST_STATUS_LABELS[(status ?? "open") as PullRequestStatusValue] ??
    PULL_REQUEST_STATUS_LABELS.open
  );
}

/** Initials for an avatar fallback: "octocat" becomes "OC". */
function initials(login: string | null | undefined): string {
  const trimmed = (login ?? "").trim();
  if (trimmed === "") {
    return "?";
  }
  return trimmed.slice(0, 2).toUpperCase();
}

/* -------------------------------------------------------------------------- */
/* Cells                                                                      */
/* -------------------------------------------------------------------------- */

/** The base and head refs, elided so both ends of a long branch name survive. */
function RefPair({ base, head }: { base: string; head: string }): React.JSX.Element {
  return (
    <span className="flex min-w-0 items-center gap-1 font-mono text-[11px] text-muted-foreground">
      <span className="truncate" title={base}>
        {truncateMiddle(base, 24)}
      </span>
      <span aria-hidden="true">&larr;</span>
      <span className="truncate" title={head}>
        {truncateMiddle(head, 28)}
      </span>
    </span>
  );
}

/** Added and removed line counts. Silent when the diff carries neither. */
function DiffStat({
  additions,
  deletions,
}: {
  additions: number;
  deletions: number;
}): React.JSX.Element {
  if (additions === 0 && deletions === 0) {
    return <span className="text-muted-foreground">&mdash;</span>;
  }
  return (
    <span className="whitespace-nowrap font-mono text-xs">
      <span className="text-added">{`+${formatNumber(additions)}`}</span>
      <span className="text-muted-foreground"> / </span>
      <span className="text-removed">{`-${formatNumber(deletions)}`}</span>
    </span>
  );
}

/** A count, or an em dash when it is zero — a bare "0" reads as a measurement. */
function CountCell({ value }: { value: number }): React.JSX.Element {
  return value === 0 ? (
    <span className="text-muted-foreground">&mdash;</span>
  ) : (
    <span className="font-mono text-xs tabular-nums">{formatNumber(value)}</span>
  );
}

/** Explains an unscored risk cell while a job is still in flight. */
function AnalysisPending({ status }: { status: string }): React.JSX.Element | null {
  if (status !== "pending" && status !== "running") {
    return null;
  }
  return (
    <span className="whitespace-nowrap text-[11px] text-muted-foreground">Analysing…</span>
  );
}

/* -------------------------------------------------------------------------- */
/* Table                                                                      */
/* -------------------------------------------------------------------------- */

/** Props for {@link PullRequestTable}. */
export interface PullRequestTableProps {
  /** The rows to render — already filtered and ordered by the caller. */
  pullRequests: readonly PullRequest[];
  /** Owning repository, for the row links. */
  repositoryId: UUID;
  /** Render skeleton rows instead of content. */
  isLoading?: boolean;
  /** Render {@link ErrorState} instead of the table. */
  error?: unknown;
  /** Retry handler passed to the error state. */
  onRetry?: () => void;
  /** Heading of the empty state. */
  emptyTitle?: string;
  /** Body of the empty state. */
  emptyDescription?: React.ReactNode;
  /** Action offered by the empty state, e.g. "Clear filters". */
  emptyAction?: React.ReactNode;
  /** Skeleton rows while loading. Default `8`. */
  skeletonRows?: number;
  className?: string;
}

const COLUMN_COUNT = 8;

export function PullRequestTable({
  pullRequests,
  repositoryId,
  isLoading = false,
  error,
  onRetry,
  emptyTitle = "No pull requests",
  emptyDescription,
  emptyAction,
  skeletonRows = 8,
  className,
}: PullRequestTableProps): React.JSX.Element {
  if (error !== undefined && error !== null) {
    return (
      <ErrorState
        error={error}
        onRetry={onRetry}
        description="The pull requests for this repository could not be loaded."
        className={className}
      />
    );
  }

  return (
    <div
      className={cn("overflow-hidden rounded-lg border border-border bg-card", className)}
      aria-busy={isLoading}
    >
      <Table containerClassName="max-h-[calc(100dvh-19rem)]">
        <TableHeader sticky>
          <TableRow>
            <TableHead className="w-[42%] min-w-[18rem]">Pull request</TableHead>
            <TableHead className="min-w-[9rem]">Author</TableHead>
            <TableHead className="min-w-[7rem]">Status</TableHead>
            <TableHead className="min-w-[8rem]">Risk</TableHead>
            <TableHead className="text-right">Findings</TableHead>
            <TableHead className="text-right">Files</TableHead>
            <TableHead className="text-right">Lines</TableHead>
            <TableHead className="text-right">Updated</TableHead>
          </TableRow>
        </TableHeader>

        <TableBody>
          {isLoading
            ? Array.from({ length: Math.max(1, skeletonRows) }, (_unused, index) => (
                <TableRow key={`skeleton-${String(index)}`}>
                  {Array.from({ length: COLUMN_COUNT }, (_unused2, cell) => (
                    <TableCell key={cell}>
                      <div
                        aria-hidden="true"
                        className={cn(
                          "shimmer h-3.5 rounded bg-muted",
                          cell === 0 ? "w-full max-w-[20rem]" : "w-14",
                          cell > 3 && "ml-auto",
                        )}
                      />
                    </TableCell>
                  ))}
                </TableRow>
              ))
            : null}

          {!isLoading && pullRequests.length === 0 ? (
            <TableEmpty colSpan={COLUMN_COUNT} icon={<Inbox />} action={emptyAction}>
              <span className="font-medium text-foreground">{emptyTitle}</span>
              {emptyDescription === undefined ? null : (
                <span className="mt-1 block max-w-md text-balance">{emptyDescription}</span>
              )}
            </TableEmpty>
          ) : null}

          {!isLoading
            ? pullRequests.map((pr) => {
                const style = statusStyle(pr.status);
                const StatusIcon = style.icon;
                const href = pullRequestPath(repositoryId, pr.id);

                return (
                  <TableRow key={pr.id}>
                    {/* Pull request -------------------------------------- */}
                    <TableCell className="max-w-0">
                      <div className="flex min-w-0 flex-col gap-1">
                        <div className="flex min-w-0 items-baseline gap-2">
                          <Link
                            to={href}
                            className="shrink-0 rounded font-mono text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                          >
                            {`#${formatNumber(pr.number)}`}
                          </Link>
                          <Link
                            to={href}
                            className="truncate rounded text-sm font-medium text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                            title={pr.title}
                          >
                            {pr.title}
                          </Link>
                          {pr.is_draft === true ? (
                            <Badge variant="secondary" className="shrink-0">
                              Draft
                            </Badge>
                          ) : null}
                        </div>
                        <RefPair base={pr.base_ref} head={pr.head_ref} />
                      </div>
                    </TableCell>

                    {/* Author -------------------------------------------- */}
                    <TableCell>
                      <span className="flex items-center gap-2">
                        <Avatar size="sm">
                          {pr.author_avatar_url == null ? null : (
                            <AvatarImage src={pr.author_avatar_url} alt="" />
                          )}
                          <AvatarFallback>{initials(pr.author_login)}</AvatarFallback>
                        </Avatar>
                        <span className="truncate text-xs text-muted-foreground">
                          {pr.author_login ?? "unknown"}
                        </span>
                      </span>
                    </TableCell>

                    {/* Status -------------------------------------------- */}
                    <TableCell>
                      <Badge variant="outline" className={style.badge}>
                        <StatusIcon aria-hidden="true" />
                        {statusLabel(pr.status)}
                      </Badge>
                    </TableCell>

                    {/* Risk ---------------------------------------------- */}
                    <TableCell>
                      <div className="flex flex-col items-start gap-0.5">
                        <RiskBadge level={pr.risk_level} score={pr.risk_score} showDot />
                        <AnalysisPending status={pr.analysis_status ?? ""} />
                      </div>
                    </TableCell>

                    {/* Findings ------------------------------------------ */}
                    <TableCell className="text-right">
                      <CountCell value={pr.findings_count ?? 0} />
                    </TableCell>

                    {/* Files --------------------------------------------- */}
                    <TableCell className="text-right">
                      <CountCell value={pr.changed_files ?? 0} />
                    </TableCell>

                    {/* Lines --------------------------------------------- */}
                    <TableCell className="text-right">
                      <DiffStat additions={pr.additions ?? 0} deletions={pr.deletions ?? 0} />
                    </TableCell>

                    {/* Updated ------------------------------------------- */}
                    <TableCell className="text-right">
                      <SimpleTooltip label={`Head ${formatSha(pr.head_sha)}`}>
                        <TimeAgo
                          value={pr.updated_at}
                          className="whitespace-nowrap text-xs text-muted-foreground"
                        />
                      </SimpleTooltip>
                    </TableCell>
                  </TableRow>
                );
              })
            : null}
        </TableBody>
      </Table>
    </div>
  );
}
PullRequestTable.displayName = "PullRequestTable";

export default PullRequestTable;
