/**
 * The repository scorecard: one verdict, two rings, and the watch list behind them.
 *
 * The stat row above this card already prints Health, Risk, Hotspots and Open PRs as
 * numbers, so repeating them here would be wallpaper. What this card adds is the part a
 * number cannot carry:
 *
 * 1. **A verdict.** `health_score` is a 0..100 aggregate; on its own "68" means nothing.
 *    The sentence says what 68 implies and which direction it is pointing.
 * 2. **The inventory the score was computed over** — files, symbols, dependencies. A health
 *    score over 40 files is a different claim from the same score over 4,000.
 * 3. **`high_risk_modules`.** The API ships a ranked list with a one-line `reason` per
 *    module and nothing else in the UI consumes it. That list is the actionable half of the
 *    scorecard: it names the files the score is complaining about.
 *
 * Higher is better for `health_score`; higher is worse for `risk_score`, so the two rings
 * carry opposite polarities and `ScoreRing` colours them from opposite ends of the ramp.
 */

import { AlertTriangle, FileCode2, GitFork, ShieldAlert, Boxes } from "lucide-react";
import * as React from "react";

import { ErrorState } from "@/components/common/ErrorState";
import { ScoreRing } from "@/components/common/ScoreRing";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatCompact, formatNumber, truncateMiddle } from "@/lib/format";
import { riskLevelFromScore, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { HighRiskModule, RepositoryHealth } from "@/types";

/** How many modules from `high_risk_modules` the watch list shows. */
const WATCH_LIST_SIZE = 4;

export interface HealthScoreCardProps {
  /** `GET /repositories/{id}/health`. */
  health: RepositoryHealth | undefined;
  /** The health request is in flight and nothing is cached yet. */
  isLoading?: boolean;
  /** Why health could not be read, if it could not. */
  error?: unknown;
  /** Re-read the health payload. */
  onRetry?: () => void;
  className?: string;
}

/**
 * One sentence per health band.
 *
 * Deliberately about *what to do*, not about the number: a scorecard that only restates its
 * own figure is a decoration.
 */
function verdict(score: number | undefined): { headline: string; detail: string } {
  if (score === undefined) {
    return {
      headline: "Not scored yet",
      detail: "Index this repository to produce a health score.",
    };
  }
  if (score >= 80) {
    return {
      headline: "Healthy",
      detail: "Complexity, tests and security all sit inside their expected bands.",
    };
  }
  if (score >= 60) {
    return {
      headline: "Watch",
      detail: "Individual modules are dragging the score down rather than the codebase as a whole.",
    };
  }
  if (score >= 40) {
    return {
      headline: "Needs attention",
      detail: "Several signals are weak at once — read the breakdown before the next big change.",
    };
  }
  return {
    headline: "At risk",
    detail: "Reviewing changes here costs more than it should. Start with the watch list.",
  };
}

/** A label/figure pair from the inventory row. */
function Inventory({
  icon: Icon,
  label,
  value,
}: {
  icon: typeof FileCode2;
  label: string;
  value: number | undefined;
}): React.JSX.Element {
  return (
    <div className="min-w-0">
      <dt className="flex items-center gap-1.5 text-[11px] uppercase tracking-wide text-muted-foreground">
        <Icon className="size-3 shrink-0" aria-hidden="true" />
        <span className="truncate">{label}</span>
      </dt>
      <dd className="mt-0.5 font-mono text-sm tabular-nums text-foreground">
        {formatCompact(value)}
      </dd>
    </div>
  );
}

/** One row of the watch list: the module, its score, and why it is here. */
function WatchRow({ module: entry }: { module: HighRiskModule }): React.JSX.Element {
  const tone = riskTone(riskLevelFromScore(entry.risk_score));
  const reason =
    entry.reason ??
    `Complexity ${formatNumber(entry.complexity ?? 0)} · ${formatNumber(entry.fan_in ?? 0)} dependents · ${formatNumber(entry.churn_30d ?? 0)} changes in 30 days`;

  return (
    <li className="flex items-baseline gap-2">
      <span aria-hidden="true" className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", tone.dot)} />
      <SimpleTooltip label={`${entry.path} — ${reason}`} side="top">
        <span className="min-w-0 flex-1 truncate font-mono text-xs text-foreground">
          {truncateMiddle(entry.path, 40)}
        </span>
      </SimpleTooltip>
      <span className={cn("shrink-0 font-mono text-xs tabular-nums", tone.text)}>
        {formatNumber(entry.risk_score ?? 0, 0)}
        <span className="sr-only"> risk score out of 100</span>
      </span>
    </li>
  );
}

export function HealthScoreCard({
  health,
  isLoading = false,
  error,
  onRetry,
  className,
}: HealthScoreCardProps): React.JSX.Element {
  const modules = (health?.high_risk_modules ?? []).slice(0, WATCH_LIST_SIZE);
  const summary = verdict(health?.health_score);

  return (
    <Card className={cn("flex flex-col", className)}>
      <CardHeader className="pb-3">
        <CardTitle className="text-sm">Scorecard</CardTitle>
        <CardDescription>What the aggregate score is made of.</CardDescription>
      </CardHeader>

      <CardContent className="flex flex-1 flex-col gap-4">
        {error !== undefined && error !== null ? (
          <ErrorState
            error={error}
            size="sm"
            title="Health unavailable"
            onRetry={onRetry}
            className="flex-1"
          />
        ) : isLoading ? (
          <div className="flex flex-1 flex-col gap-4" role="status" aria-label="Loading health">
            <div className="flex items-center gap-4">
              <Skeleton className="size-[104px] shrink-0 rounded-full" />
              <div className="min-w-0 flex-1 space-y-2">
                <Skeleton className="h-4 w-24" />
                <Skeleton className="h-3 w-full" />
                <Skeleton className="h-3 w-4/5" />
              </div>
            </div>
            <Skeleton className="h-px w-full" />
            <div className="grid grid-cols-3 gap-3">
              <Skeleton className="h-9" />
              <Skeleton className="h-9" />
              <Skeleton className="h-9" />
            </div>
          </div>
        ) : (
          <>
            <div className="flex items-center gap-4">
              <ScoreRing
                value={health?.health_score ?? null}
                label="Health"
                size="lg"
                polarity="higher-is-better"
                ariaLabel="Repository health score"
              />
              <div className="min-w-0 flex-1 space-y-1.5">
                <p className="text-sm font-medium text-foreground">{summary.headline}</p>
                <p className="text-xs leading-relaxed text-muted-foreground">{summary.detail}</p>
                <div className="flex items-center gap-1.5 pt-0.5">
                  <ShieldAlert
                    className={cn(
                      "size-3.5",
                      riskTone(riskLevelFromScore(health?.risk_score)).text,
                    )}
                    aria-hidden="true"
                  />
                  <span className="text-xs text-muted-foreground">
                    Risk{" "}
                    <span className="font-mono tabular-nums text-foreground">
                      {formatNumber(health?.risk_score, 0)}
                    </span>
                    {" / 100"}
                  </span>
                </div>
              </div>
            </div>

            <Separator />

            <dl className="grid grid-cols-3 gap-3">
              <Inventory icon={FileCode2} label="Files" value={health?.files} />
              <Inventory icon={Boxes} label="Symbols" value={health?.symbols} />
              <Inventory icon={GitFork} label="Edges" value={health?.dependencies} />
            </dl>

            <Separator />

            <div className="flex min-h-0 flex-1 flex-col gap-2">
              <h4 className="flex items-center gap-1.5 text-[11px] uppercase tracking-wide text-muted-foreground">
                <AlertTriangle className="size-3" aria-hidden="true" />
                Watch list
              </h4>
              {modules.length === 0 ? (
                <p className="text-xs leading-relaxed text-muted-foreground">
                  No module is flagged. Nothing here combines high complexity, heavy churn and a
                  wide dependent set.
                </p>
              ) : (
                <ul className="space-y-1.5">
                  {modules.map((entry) => (
                    <WatchRow key={entry.path} module={entry} />
                  ))}
                </ul>
              )}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}

export default HealthScoreCard;
