/**
 * The repository list, in either of its two shapes.
 *
 * `grid` is the browsing shape — cards, one health ring each, good for a dozen repositories
 * you recognise by name. `table` is the scanning shape — one row per repository with the same
 * facts in fixed columns, so freshness and health line up vertically and an outlier is visible
 * without reading. Both render from the same data and the same {@link RepositoryMetrics}, so
 * the toggle is genuinely a view preference and never changes what is shown.
 *
 * Like {@link RepositoryCard}, this component fetches nothing: `repositories` and `metrics`
 * come from the page, which owns the query state, the URL and the filters. That keeps the
 * three states below honest — `isLoading` is the page's first load, not a private one.
 *
 * ## The three states
 *
 * - **loading** — skeletons in the shape of the chosen view, never a spinner.
 * - **error** — `ErrorState`, which prints the API's own message plus its request id.
 * - **empty** — `EmptyState`, with wording the caller supplies: "no repositories connected yet"
 *   and "no repositories match these filters" need different next actions, and only the caller
 *   knows which one this is.
 */

import { FolderGit2, GitPullRequest, Play, Search } from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { LanguageDot } from "@/components/common/LanguageDot";
import { LoadingState } from "@/components/common/LoadingState";
import { RiskBadge } from "@/components/common/RiskBadge";
import { TimeAgo } from "@/components/common/TimeAgo";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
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
import { formatNumber, formatSha } from "@/lib/format";
import { riskLevelFromScore } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { Repository, UUID } from "@/types";

import { RepositoryCard, RepositoryCardSkeleton, type RepositoryMetrics } from "./RepositoryCard";

/** Which shape the list renders in. Persisted by the page in the URL, not in a store. */
export type RepositoryListView = "grid" | "table";

/** Props for {@link RepositoryList}. */
export interface RepositoryListProps {
  /** The current page of repositories, already filtered by the caller. */
  repositories: readonly Repository[];
  /** Health and open-PR counts, keyed by repository id. */
  metrics?: ReadonlyMap<UUID, RepositoryMetrics>;
  view: RepositoryListView;
  /** First load with nothing cached. */
  isLoading?: boolean;
  /** Whatever the list query rejected with. */
  error?: unknown;
  /** Retry handler for the error state. */
  onRetry?: () => void;
  /** Wire the per-row *Analyze* action. Omit to hide it. */
  onAnalyze?: (repository: Repository) => void;
  /** Id of the repository whose analyze request is in flight. */
  analyzingId?: UUID | null;
  /** How many skeleton rows/cards to draw while loading. Default `6`. */
  skeletonCount?: number;
  /** Empty-state headline. */
  emptyTitle?: string;
  /** Empty-state body. */
  emptyDescription?: React.ReactNode;
  /** Empty-state primary action. */
  emptyAction?: React.ReactNode;
  /** Empty-state secondary action, e.g. "Clear filters". */
  emptySecondaryAction?: React.ReactNode;
  className?: string;
}

/** Columns of the table view, in order. */
const TABLE_COLUMNS = [
  "Repository",
  "Language",
  "Health",
  "Open PRs",
  "Last indexed",
  "Analysis",
] as const;

/* -------------------------------------------------------------------------- */
/* Table row                                                                  */
/* -------------------------------------------------------------------------- */

function RepositoryRow({
  repository,
  metrics,
  onAnalyze,
  isAnalyzing,
}: {
  repository: Repository;
  metrics: RepositoryMetrics | undefined;
  onAnalyze?: (repository: Repository) => void;
  isAnalyzing: boolean;
}): React.JSX.Element {
  const isIndexed = repository.last_indexed_at !== null && repository.last_indexed_at !== undefined;
  const isDisconnected = repository.is_active === false;
  const analysisPaused = repository.analysis_enabled === false;
  const metricsLoading = metrics?.isLoading === true;

  // Health is "higher is better", so the risk band has to be read off the inverse — otherwise a
  // healthy repository would wear a critical chip.
  const healthScore = isIndexed ? (metrics?.health?.health_score ?? null) : null;
  const openPrCount = metrics?.openPrCount ?? null;

  return (
    <TableRow className={cn(isDisconnected && "opacity-70")}>
      <TableCell className="max-w-[22rem]">
        <div className="flex min-w-0 flex-col gap-0.5">
          <Link
            to={`/repositories/${repository.id}`}
            className="min-w-0 truncate rounded text-sm font-medium text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <span className="text-muted-foreground">{repository.owner}</span>
            <span className="text-muted-foreground/60">/</span>
            <span>{repository.name}</span>
          </Link>
          <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
            {repository.is_private === true ? "Private" : "Public"}
            <span aria-hidden>·</span>
            <span className="truncate font-mono">{repository.default_branch ?? "main"}</span>
            {isDisconnected ? (
              <Badge variant="warning" className="ml-1">
                Disconnected
              </Badge>
            ) : null}
          </span>
        </div>
      </TableCell>

      <TableCell>
        <LanguageDot language={repository.primary_language} showLabel />
      </TableCell>

      <TableCell>
        {metricsLoading && healthScore === null ? (
          <Skeleton className="h-4 w-16" />
        ) : healthScore === null ? (
          <span className="text-xs text-muted-foreground">Not scored</span>
        ) : (
          <SimpleTooltip label="Repository health: complexity, tests, security and recent pull-request risk. Higher is better.">
            <RiskBadge
              level={riskLevelFromScore(100 - healthScore)}
              score={Math.round(healthScore)}
              size="sm"
              showDot
            />
          </SimpleTooltip>
        )}
      </TableCell>

      <TableCell className="tabular-nums">
        {metricsLoading && openPrCount === null ? (
          <Skeleton className="h-4 w-8" />
        ) : openPrCount === null ? (
          <span className="text-muted-foreground">—</span>
        ) : (
          <span className="flex items-center gap-1.5 text-sm">
            <GitPullRequest className="size-3.5 text-muted-foreground" aria-hidden />
            {formatNumber(openPrCount)}
          </span>
        )}
      </TableCell>

      <TableCell className="whitespace-nowrap text-sm text-muted-foreground">
        {isIndexed ? (
          <span className="flex items-center gap-2">
            <TimeAgo value={repository.last_indexed_at} />
            {repository.last_indexed_sha === null ||
            repository.last_indexed_sha === undefined ? null : (
              <span className="font-mono text-[11px] text-muted-foreground/80">
                {formatSha(repository.last_indexed_sha)}
              </span>
            )}
          </span>
        ) : (
          "Never"
        )}
      </TableCell>

      <TableCell>
        {analysisPaused ? (
          <Badge variant="secondary">Paused</Badge>
        ) : (
          <Badge variant="success" className="font-normal">
            Enabled
          </Badge>
        )}
      </TableCell>

      <TableCell className="text-right">
        {onAnalyze === undefined ? null : (
          <Button
            variant="ghost"
            size="sm"
            loading={isAnalyzing}
            disabled={isDisconnected || analysisPaused}
            aria-label={`Analyze ${repository.full_name}`}
            onClick={() => {
              onAnalyze(repository);
            }}
          >
            {isAnalyzing ? null : <Play aria-hidden />}
            {isIndexed ? "Re-analyze" : "Analyze"}
          </Button>
        )}
      </TableCell>
    </TableRow>
  );
}

/* -------------------------------------------------------------------------- */
/* List                                                                       */
/* -------------------------------------------------------------------------- */

export function RepositoryList({
  repositories,
  metrics,
  view,
  isLoading = false,
  error,
  onRetry,
  onAnalyze,
  analyzingId,
  skeletonCount = 6,
  emptyTitle = "No repositories",
  emptyDescription,
  emptyAction,
  emptySecondaryAction,
  className,
}: RepositoryListProps): React.JSX.Element {
  const skeletons = Math.max(1, Math.floor(skeletonCount));

  if (error !== null && error !== undefined) {
    return (
      <ErrorState
        className={className}
        error={error}
        title="The repository list could not be loaded"
        onRetry={onRetry}
      />
    );
  }

  if (isLoading && repositories.length === 0) {
    return view === "grid" ? (
      <div
        role="status"
        aria-live="polite"
        aria-label="Loading repositories"
        className={cn("grid gap-3 sm:grid-cols-2 xl:grid-cols-3", className)}
      >
        {Array.from({ length: skeletons }, (_unused, index) => (
          <RepositoryCardSkeleton key={index} />
        ))}
      </div>
    ) : (
      <LoadingState
        className={className}
        variant="table"
        rows={skeletons}
        columns={TABLE_COLUMNS.length}
        label="Loading repositories"
      />
    );
  }

  if (repositories.length === 0) {
    return (
      <EmptyState
        className={className}
        icon={emptyAction === undefined ? Search : FolderGit2}
        title={emptyTitle}
        description={emptyDescription}
        action={emptyAction}
        secondaryAction={emptySecondaryAction}
      />
    );
  }

  if (view === "grid") {
    return (
      <ul className={cn("grid list-none gap-3 sm:grid-cols-2 xl:grid-cols-3", className)}>
        {repositories.map((repository) => (
          <li key={repository.id} className="flex min-w-0">
            <RepositoryCard
              className="w-full"
              repository={repository}
              metrics={metrics?.get(repository.id)}
              onAnalyze={onAnalyze}
              isAnalyzing={analyzingId === repository.id}
            />
          </li>
        ))}
      </ul>
    );
  }

  return (
    <div className={cn("overflow-hidden rounded-lg border border-border bg-card", className)}>
      <Table>
        <TableHeader>
          <TableRow className="hover:bg-transparent">
            {TABLE_COLUMNS.map((column) => (
              <TableHead key={column}>{column}</TableHead>
            ))}
            <TableHead className="text-right">
              <span className="sr-only">Actions</span>
            </TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {repositories.map((repository) => (
            <RepositoryRow
              key={repository.id}
              repository={repository}
              metrics={metrics?.get(repository.id)}
              onAnalyze={onAnalyze}
              isAnalyzing={analyzingId === repository.id}
            />
          ))}
        </TableBody>
      </Table>
    </div>
  );
}
