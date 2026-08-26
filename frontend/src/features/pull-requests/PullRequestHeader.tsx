/**
 * The pull-request page header: identity first, then the two actions worth having here.
 *
 * ## The GitHub link is not decoration
 *
 * The PR is the primary interface and this page is the second place a reviewer looks, so
 * "View on GitHub" is a first-class control rather than a footnote. It is the way back to
 * where the conversation actually happens.
 *
 * ## Re-analyze always forces
 *
 * `POST /pull-requests/{id}/analyze` is idempotent on `(job_type, repository, head_sha,
 * base_sha)`: without `force` it returns the *existing* job for a head that has already been
 * analysed, so a button that omitted it would appear to do nothing on exactly the PR someone
 * is most likely to press it on. The page therefore passes `force: true`; this component only
 * reports the intent.
 */

import {
  ArrowLeft,
  ExternalLink,
  GitCommitHorizontal,
  GitMerge,
  GitPullRequest,
  GitPullRequestClosed,
  RefreshCw,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { RiskBadge } from "@/components/common/RiskBadge";
import { TimeAgo } from "@/components/common/TimeAgo";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Separator } from "@/components/ui/separator";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { PULL_REQUEST_STATUS_LABELS, type PullRequestStatusValue } from "@/lib/constants";
import { formatNumber, formatSha } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { PullRequestBase, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Status presentation                                                        */
/* -------------------------------------------------------------------------- */

interface StatusStyle {
  readonly icon: LucideIcon;
  readonly badge: string;
}

/** Same vocabulary as the list table, so the two screens agree. */
const STATUS_STYLES: Record<PullRequestStatusValue, StatusStyle> = {
  open: { icon: GitPullRequest, badge: "border-risk-low/30 bg-risk-low/10 text-risk-low" },
  merged: { icon: GitMerge, badge: "border-chart-4/30 bg-chart-4/10 text-chart-4" },
  closed: {
    icon: GitPullRequestClosed,
    badge: "border-destructive/30 bg-destructive/10 text-destructive",
  },
};

function initials(login: string | null | undefined): string {
  const trimmed = (login ?? "").trim();
  return trimmed === "" ? "?" : trimmed.slice(0, 2).toUpperCase();
}

/** A ref with the commit it currently points at. */
function RefChip({
  label,
  gitRef,
  sha,
}: {
  label: string;
  gitRef: string;
  sha: string;
}): React.JSX.Element {
  return (
    <SimpleTooltip label={`${label}: ${gitRef} at ${formatSha(sha, 12)}`}>
      <span className="inline-flex max-w-[16rem] items-center gap-1.5 rounded-md border border-border bg-muted/50 px-1.5 py-0.5">
        <span className="truncate font-mono text-xs text-foreground">{gitRef}</span>
        <span className="flex shrink-0 items-center gap-0.5 font-mono text-[10px] text-muted-foreground">
          <GitCommitHorizontal className="size-3" aria-hidden="true" />
          {formatSha(sha)}
        </span>
      </span>
    </SimpleTooltip>
  );
}

/* -------------------------------------------------------------------------- */
/* Header                                                                     */
/* -------------------------------------------------------------------------- */

/** Props for {@link PullRequestHeader}. */
export interface PullRequestHeaderProps {
  /**
   * The pull request. Typed as {@link PullRequestBase} so both the list model and the detail
   * model satisfy it — the header never touches `changed_files`, the one field whose type
   * differs between them.
   */
  pullRequest: PullRequestBase;
  /** Owning repository, for the "back to pull requests" link. */
  repositoryId: UUID;
  /** Called when "Re-analyze" is pressed. The page decides to force the re-run. */
  onReanalyze?: () => void;
  /** Disables the button and shows its spinner while a run is being queued. */
  isReanalyzing?: boolean;
  /**
   * Live progress line for an in-flight job, e.g. "AI reasoning · 72%". Rendered beside the
   * refs so it sits where the eye already is when someone presses Re-analyze.
   */
  jobStatus?: React.ReactNode;
  className?: string;
}

export function PullRequestHeader({
  pullRequest,
  repositoryId,
  onReanalyze,
  isReanalyzing = false,
  jobStatus,
  className,
}: PullRequestHeaderProps): React.JSX.Element {
  const status = (pullRequest.status ?? "open") as PullRequestStatusValue;
  const style = STATUS_STYLES[status] ?? STATUS_STYLES.open;
  const StatusIcon = style.icon;
  const additions = pullRequest.additions ?? 0;
  const deletions = pullRequest.deletions ?? 0;

  return (
    <header className={cn("flex flex-col gap-3", className)}>
      {/* Breadcrumb ------------------------------------------------------ */}
      <div>
        <Link
          to={repositorySectionPath(repositoryId, "pulls")}
          className="inline-flex items-center gap-1.5 rounded text-xs text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <ArrowLeft className="size-3.5" aria-hidden="true" />
          All pull requests
        </Link>
      </div>

      {/* Title row ------------------------------------------------------- */}
      <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
        <div className="min-w-0 flex-1">
          <h1 className="flex flex-wrap items-baseline gap-x-2 gap-y-1 text-xl font-semibold leading-tight tracking-tight text-foreground">
            <span className="min-w-0 break-words">{pullRequest.title}</span>
            <span className="font-mono text-base font-normal text-muted-foreground">
              {`#${formatNumber(pullRequest.number)}`}
            </span>
          </h1>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <RiskBadge
            level={pullRequest.risk_level}
            score={pullRequest.risk_score}
            size="lg"
            showDot
          />
          <Button variant="outline" size="sm" asChild>
            <a href={pullRequest.html_url} target="_blank" rel="noreferrer noopener">
              <ExternalLink aria-hidden="true" />
              View on GitHub
            </a>
          </Button>
          {onReanalyze === undefined ? null : (
            <Button size="sm" onClick={onReanalyze} loading={isReanalyzing}>
              <RefreshCw aria-hidden="true" />
              Re-analyze
            </Button>
          )}
        </div>
      </div>

      {/* Metadata row ---------------------------------------------------- */}
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 text-xs text-muted-foreground">
        <Badge variant="outline" className={style.badge}>
          <StatusIcon aria-hidden="true" />
          {PULL_REQUEST_STATUS_LABELS[status] ?? PULL_REQUEST_STATUS_LABELS.open}
        </Badge>

        {pullRequest.is_draft === true ? <Badge variant="secondary">Draft</Badge> : null}

        <span className="flex items-center gap-1.5">
          <Avatar size="xs">
            {pullRequest.author_avatar_url == null ? null : (
              <AvatarImage src={pullRequest.author_avatar_url} alt="" />
            )}
            <AvatarFallback>{initials(pullRequest.author_login)}</AvatarFallback>
          </Avatar>
          <span className="font-medium text-foreground">
            {pullRequest.author_login ?? "unknown"}
          </span>
          <span>opened</span>
          <TimeAgo value={pullRequest.opened_at ?? pullRequest.created_at} />
        </span>

        <Separator orientation="vertical" className="h-4" />

        <span className="flex flex-wrap items-center gap-1.5">
          <RefChip label="Base" gitRef={pullRequest.base_ref} sha={pullRequest.base_sha} />
          <span aria-hidden="true">&larr;</span>
          <RefChip label="Head" gitRef={pullRequest.head_ref} sha={pullRequest.head_sha} />
        </span>

        {additions === 0 && deletions === 0 ? null : (
          <>
            <Separator orientation="vertical" className="h-4" />
            <span className="font-mono">
              <span className="text-added">{`+${formatNumber(additions)}`}</span>
              <span> / </span>
              <span className="text-removed">{`-${formatNumber(deletions)}`}</span>
            </span>
          </>
        )}

        {jobStatus === undefined || jobStatus === null ? null : (
          <>
            <Separator orientation="vertical" className="h-4" />
            <span
              className="flex items-center gap-1.5 text-foreground"
              role="status"
              aria-live="polite"
            >
              <RefreshCw className="size-3.5 animate-spin" aria-hidden="true" />
              {jobStatus}
            </span>
          </>
        )}
      </div>
    </header>
  );
}
PullRequestHeader.displayName = "PullRequestHeader";

export default PullRequestHeader;
