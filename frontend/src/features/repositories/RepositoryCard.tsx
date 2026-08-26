/**
 * One connected repository, as a card.
 *
 * ## Presentational on purpose
 *
 * The card fetches nothing. `GET /repositories` answers with `RepositoryRead`, which carries
 * identity, visibility, language and index freshness but **not** health and **not** the open
 * pull-request count — those live behind `GET /repositories/{id}/health` and
 * `GET /repositories/{id}/pull-requests`, one request each, per repository. Firing them from
 * inside the card would mean a hidden request fan-out on every render of every list that ever
 * reuses it, so the owner of the list fetches them in one batch and hands each card its slice
 * as {@link RepositoryMetrics}. `RepositoriesPage` does exactly that with `useQueries`.
 *
 * A card with no `metrics` is a complete, honest card: the ring reads "—" and the PR count is
 * omitted rather than guessed. `metrics.isLoading` swaps those two spots for skeletons.
 *
 * ## What the ring means
 *
 * `health_score` is `0..100` and **higher is better**, so the ring is drawn with
 * `polarity="higher-is-better"` — green at 90, red at 20. A repository that has never been
 * indexed has no evidence to score, and `RepositoryHealth` returns the fully zeroed scorecard
 * for it; the card detects that (`last_indexed_at === null`) and shows an empty ring instead of
 * a red 0, because "not measured" and "measured as terrible" are different facts.
 */

import {
  GitPullRequest,
  History,
  Lock,
  Play,
  ScanSearch,
  Unlink,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { Link } from "react-router-dom";

import { LanguageDot } from "@/components/common/LanguageDot";
import { ScoreRing } from "@/components/common/ScoreRing";
import { TimeAgo } from "@/components/common/TimeAgo";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatCount, formatNumber, formatSha } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Repository, RepositoryHealth } from "@/types";

/* -------------------------------------------------------------------------- */
/* Shared metric slice                                                        */
/* -------------------------------------------------------------------------- */

/**
 * The two per-repository aggregates a list row shows but `RepositoryRead` does not carry.
 *
 * Supplied by whoever owns the list, so N rows cost two batched fetches rather than 2N
 * uncoordinated ones. Every field is optional: absent means "not asked for", `null` means
 * "asked for and the server had nothing".
 */
export interface RepositoryMetrics {
  /** `GET /repositories/{id}/health`. */
  health?: RepositoryHealth | null;
  /** `total` from `GET /repositories/{id}/pull-requests?status=open`. */
  openPrCount?: number | null;
  /** Either request is still in flight — render skeletons in their place. */
  isLoading?: boolean;
}

/** Props for {@link RepositoryCard}. */
export interface RepositoryCardProps extends Omit<React.HTMLAttributes<HTMLDivElement>, "children"> {
  repository: Repository;
  /** Health and open-PR count, fetched by the list. */
  metrics?: RepositoryMetrics;
  /** Wire the quick *Analyze* action. Omit to hide it. */
  onAnalyze?: (repository: Repository) => void;
  /** Show the analyze button as busy — an index job for this repository is being queued. */
  isAnalyzing?: boolean;
}

/** Initials for the owner avatar: `facebook` → `FA`, `my-org` → `MO`. */
function ownerInitials(owner: string): string {
  const parts = owner.split(/[-_. ]+/).filter((part) => part.length > 0);
  const first = parts[0] ?? owner;
  const second = parts[1];
  if (second !== undefined) {
    return `${first.slice(0, 1)}${second.slice(0, 1)}`.toUpperCase();
  }
  return first.slice(0, 2).toUpperCase() || "?";
}

/** A label/value pair from the metric row. */
function Metric({
  icon: Icon,
  label,
  children,
}: {
  icon: LucideIcon;
  label: string;
  children: React.ReactNode;
}): React.JSX.Element {
  return (
    <span className="flex min-w-0 items-center gap-1.5 text-xs text-muted-foreground">
      <Icon className="size-3.5 shrink-0" aria-hidden />
      <span className="sr-only">{label}: </span>
      <span className="truncate">{children}</span>
    </span>
  );
}

export const RepositoryCard = React.forwardRef<HTMLDivElement, RepositoryCardProps>(
  ({ repository, metrics, onAnalyze, isAnalyzing = false, className, ...props }, ref) => {
    const isIndexed = repository.last_indexed_at !== null && repository.last_indexed_at !== undefined;
    const isPrivate = repository.is_private === true;
    const isDisconnected = repository.is_active === false;
    const analysisPaused = repository.analysis_enabled === false;

    const metricsLoading = metrics?.isLoading === true;
    // Never scored until there is an indexed snapshot to score — see the module note.
    const healthScore = isIndexed ? (metrics?.health?.health_score ?? null) : null;
    const openPrCount = metrics?.openPrCount ?? null;

    return (
      <Card
        ref={ref}
        className={cn(
          "flex min-w-0 flex-col gap-3 p-3.5 transition-colors hover:border-border/80 hover:bg-card/80",
          isDisconnected && "opacity-75",
          className,
        )}
        {...props}
      >
        {/* Identity ------------------------------------------------------- */}
        <div className="flex min-w-0 items-start gap-3">
          <span
            aria-hidden
            className="mt-0.5 flex size-8 shrink-0 items-center justify-center rounded-md border border-border bg-muted font-mono text-[11px] font-medium text-muted-foreground"
          >
            {ownerInitials(repository.owner)}
          </span>

          <div className="min-w-0 flex-1">
            <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
              <Link
                to={`/repositories/${repository.id}`}
                className="min-w-0 max-w-full truncate rounded text-sm font-semibold tracking-tight text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <span className="text-muted-foreground">{repository.owner}</span>
                <span className="text-muted-foreground/60">/</span>
                <span>{repository.name}</span>
              </Link>

              {isPrivate ? (
                <Badge variant="outline" className="gap-1 font-normal">
                  <Lock aria-hidden />
                  Private
                </Badge>
              ) : (
                <Badge variant="outline" className="font-normal text-muted-foreground">
                  Public
                </Badge>
              )}

              {isDisconnected ? (
                <SimpleTooltip label="The GitHub App no longer covers this repository. Its indexed history is kept.">
                  <Badge variant="warning" className="gap-1">
                    <Unlink aria-hidden />
                    Disconnected
                  </Badge>
                </SimpleTooltip>
              ) : null}

              {analysisPaused ? (
                <SimpleTooltip label="Automatic analysis is off: pushes and pull requests are ignored until it is re-enabled.">
                  <Badge variant="secondary">Paused</Badge>
                </SimpleTooltip>
              ) : null}
            </div>

            <div className="mt-1.5 flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
              <LanguageDot language={repository.primary_language} showLabel />
              <span className="truncate font-mono text-xs text-muted-foreground">
                {repository.default_branch ?? "main"}
              </span>
            </div>
          </div>

          {/* Health ring -------------------------------------------------- */}
          <div className="shrink-0">
            {metricsLoading && healthScore === null ? (
              <Skeleton className="size-11 rounded-full" />
            ) : (
              <SimpleTooltip
                label={
                  isIndexed
                    ? `Health ${formatNumber(Math.round(healthScore ?? 0))} of 100 — complexity, tests, security and recent pull-request risk.`
                    : "Not indexed yet, so there is nothing to score."
                }
              >
                <ScoreRing
                  value={healthScore}
                  size="sm"
                  label="Health"
                  showValue
                  ariaLabel={`Health score for ${repository.full_name}`}
                />
              </SimpleTooltip>
            )}
          </div>
        </div>

        {/* Metrics -------------------------------------------------------- */}
        <div className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-1.5">
          {metricsLoading && openPrCount === null ? (
            <Skeleton className="h-3.5 w-24" />
          ) : openPrCount === null ? null : (
            <Metric icon={GitPullRequest} label="Open pull requests">
              {formatCount(openPrCount, "open PR")}
            </Metric>
          )}

          <Metric icon={History} label="Last indexed">
            {isIndexed ? (
              <>
                <TimeAgo value={repository.last_indexed_at} />
                {repository.last_indexed_sha === null || repository.last_indexed_sha === undefined ? null : (
                  <span className="ml-1.5 font-mono text-[11px] text-muted-foreground/80">
                    {formatSha(repository.last_indexed_sha)}
                  </span>
                )}
              </>
            ) : (
              "Never indexed"
            )}
          </Metric>
        </div>

        {/* Actions -------------------------------------------------------- */}
        <div className="mt-auto flex items-center gap-2 border-t border-border pt-3">
          {onAnalyze === undefined ? null : (
            <Button
              variant="outline"
              size="sm"
              loading={isAnalyzing}
              disabled={isDisconnected || analysisPaused}
              onClick={() => {
                onAnalyze(repository);
              }}
            >
              {isAnalyzing ? null : <Play aria-hidden />}
              {isIndexed ? "Re-analyze" : "Analyze"}
            </Button>
          )}
          <Button variant="ghost" size="sm" asChild>
            <Link to={`/repositories/${repository.id}`}>
              <ScanSearch aria-hidden />
              Inspect
            </Link>
          </Button>
        </div>
      </Card>
    );
  },
);
RepositoryCard.displayName = "RepositoryCard";

/** Card-shaped placeholder matching {@link RepositoryCard}'s geometry. */
export function RepositoryCardSkeleton(): React.JSX.Element {
  return (
    <Card aria-hidden className="flex flex-col gap-3 p-3.5">
      <div className="flex items-start gap-3">
        <Skeleton className="size-8 rounded-md" />
        <div className="flex-1 space-y-2">
          <Skeleton className="h-4 w-40" />
          <Skeleton className="h-3 w-24" />
        </div>
        <Skeleton className="size-11 rounded-full" />
      </div>
      <div className="flex gap-4">
        <Skeleton className="h-3.5 w-20" />
        <Skeleton className="h-3.5 w-28" />
      </div>
      <div className="flex gap-2 border-t border-border pt-3">
        <Skeleton className="h-7 w-24" />
        <Skeleton className="h-7 w-20" />
      </div>
    </Card>
  );
}
