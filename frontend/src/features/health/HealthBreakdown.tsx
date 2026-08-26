/* eslint-disable react-refresh/only-export-components -- `maintainabilityScore` is the documented derivation behind one of these bars; it belongs next to the bar it explains rather than in a shared module nothing else would import. */
/**
 * The four component scores behind `health_score`, as labelled bars.
 *
 * ## Polarity is the whole difficulty
 *
 * `RepositoryHealth` mixes directions: `security_score` and `test_score` are *higher is
 * better*, `complexity_score` is *higher is worse* (see the schema docstring in
 * `backend/app/schemas/repository.py`). A row of bars that ignored that would paint a
 * dangerously complex repository green. Every bar therefore declares its polarity, the fill
 * length always shows the raw score, and the *colour* comes from the score converted to a
 * risk ramp in the direction that matters.
 *
 * ## Maintainability is derived, and says so
 *
 * The API has no `maintainability_score` — `RepositoryHealth` carries health, risk,
 * complexity, security and test only. Rather than drop the fourth bar the spec asks for, or
 * leave a blank that explains nothing, it is computed from the two fields that genuinely
 * bear on maintainability (see {@link maintainabilityScore}) and marked **Derived** in the
 * UI, with the formula in its tooltip. If the backend later adds a real field, delete the
 * helper and read it instead.
 */

import { Bug, FlaskConical, ShieldCheck, Wrench, type LucideIcon } from "lucide-react";
import * as React from "react";

import { ErrorState } from "@/components/common/ErrorState";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatNumber } from "@/lib/format";
import { clampScore, riskLevelFromScore, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { RepositoryHealth } from "@/types";

/* -------------------------------------------------------------------------- */
/* The derived bar                                                            */
/* -------------------------------------------------------------------------- */

/** Weight of inverted complexity in {@link maintainabilityScore}. */
const MAINTAINABILITY_COMPLEXITY_WEIGHT = 0.7;

/** Weight of hotspot density in {@link maintainabilityScore}. */
const MAINTAINABILITY_HOTSPOT_WEIGHT = 0.3;

/** Explanation shown wherever the derived bar appears. */
export const MAINTAINABILITY_FORMULA =
  "Derived, not served: 70% inverted complexity + 30% inverted hotspot density (hotspots ÷ files). The API has no maintainability_score.";

/**
 * A maintainability proxy in `0..100`, higher is better.
 *
 * Two inputs, because they are the two the payload actually supports:
 *
 * - **Inverted complexity** (`100 - complexity_score`) — how much headroom the code has
 *   before a reader runs out of working memory.
 * - **Inverted hotspot density** (`1 - hotspots / files`) — whether the hard parts are
 *   contained or spread everywhere. A repository can be complex *in one place* and still be
 *   maintainable; the same complexity smeared across every file is not.
 *
 * `undefined` when neither input is known, so the bar renders as "not scored" rather than
 * as a confident 100.
 */
export function maintainabilityScore(health: RepositoryHealth | undefined): number | undefined {
  if (health === undefined) {
    return undefined;
  }
  const complexity = health.complexity_score;
  const files = health.files ?? 0;
  const hotspots = health.hotspot_count ?? 0;

  if (complexity === undefined && files === 0) {
    return undefined;
  }

  const complexityHeadroom = 100 - clampScore(complexity);
  const density = files > 0 ? Math.min(1, Math.max(0, hotspots / files)) : 0;
  const containment = (1 - density) * 100;

  return clampScore(
    complexityHeadroom * MAINTAINABILITY_COMPLEXITY_WEIGHT +
      containment * MAINTAINABILITY_HOTSPOT_WEIGHT,
  );
}

/* -------------------------------------------------------------------------- */
/* Bars                                                                       */
/* -------------------------------------------------------------------------- */

/** Which direction of a component score is the good one. */
type Polarity = "higher-is-better" | "higher-is-worse";

interface Metric {
  readonly key: string;
  readonly label: string;
  readonly icon: LucideIcon;
  readonly polarity: Polarity;
  /** One line on what the number measures — this is a developer tool, so say it plainly. */
  readonly meaning: string;
  readonly score: number | undefined;
  /** Marked as computed in the client rather than served by the API. */
  readonly derived?: boolean;
}

/**
 * Convert a component score into the risk level that should colour it.
 *
 * A *higher-is-better* score of 20 is as bad as a *higher-is-worse* score of 80, so one of
 * the two has to be flipped before it reaches the ramp.
 */
function toneFor(score: number | undefined, polarity: Polarity) {
  const value = clampScore(score);
  return riskTone(riskLevelFromScore(polarity === "higher-is-better" ? 100 - value : value));
}

function MetricBar({ metric }: { metric: Metric }): React.JSX.Element {
  const { icon: Icon, label, meaning, polarity, score, derived = false } = metric;
  const known = typeof score === "number" && Number.isFinite(score);
  const value = clampScore(score);
  const tone = toneFor(score, polarity);
  const barId = `health-bar-${metric.key}`;

  return (
    <div className="space-y-1.5">
      <div className="flex items-baseline justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5">
          <Icon className={cn("size-3.5 shrink-0", tone.text)} aria-hidden="true" />
          <span id={barId} className="truncate text-xs font-medium text-foreground">
            {label}
          </span>
          {derived ? (
            <SimpleTooltip label={MAINTAINABILITY_FORMULA} side="top">
              <Badge
                variant="outline"
                className="shrink-0 cursor-help px-1 py-0 text-[10px] font-normal text-muted-foreground"
              >
                Derived
              </Badge>
            </SimpleTooltip>
          ) : null}
        </div>
        <span className={cn("shrink-0 font-mono text-xs tabular-nums", tone.text)}>
          {known ? formatNumber(value, 0) : "—"}
        </span>
      </div>

      <div
        role="meter"
        aria-labelledby={barId}
        aria-valuenow={known ? Math.round(value) : undefined}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuetext={known ? `${String(Math.round(value))} out of 100` : "Not scored"}
        className="h-1.5 w-full overflow-hidden rounded-full bg-muted"
      >
        <div
          className={cn(
            "h-full rounded-full transition-[width] duration-500 ease-out-expo",
            tone.bg,
          )}
          style={{ width: known ? `${String(value)}%` : "0%" }}
        />
      </div>

      <p className="text-[11px] leading-relaxed text-muted-foreground">
        {meaning}
        {polarity === "higher-is-worse" ? (
          <span className="text-muted-foreground/70"> Lower is better.</span>
        ) : null}
      </p>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

export interface HealthBreakdownProps {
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

export function HealthBreakdown({
  health,
  isLoading = false,
  error,
  onRetry,
  className,
}: HealthBreakdownProps): React.JSX.Element {
  const metrics: readonly Metric[] = [
    {
      key: "complexity",
      label: "Complexity",
      icon: Bug,
      polarity: "higher-is-worse",
      meaning: "Branch density across the symbols in the latest index.",
      score: health?.complexity_score,
    },
    {
      key: "security",
      label: "Security",
      icon: ShieldCheck,
      polarity: "higher-is-better",
      meaning: "Static findings and vulnerable dependencies, weighted by severity.",
      score: health?.security_score,
    },
    {
      key: "test",
      label: "Test coverage",
      icon: FlaskConical,
      polarity: "higher-is-better",
      meaning: "Share of symbols reachable from a test in the dependency graph.",
      score: health?.test_score,
    },
    {
      key: "maintainability",
      label: "Maintainability",
      icon: Wrench,
      polarity: "higher-is-better",
      meaning: "Complexity headroom, and whether the hard parts are contained.",
      score: maintainabilityScore(health),
      derived: true,
    },
  ];

  return (
    <Card className={cn("flex flex-col", className)}>
      <CardHeader className="pb-3">
        <CardTitle className="text-sm">Breakdown</CardTitle>
        <CardDescription>The four signals behind the health score.</CardDescription>
      </CardHeader>

      <CardContent className="flex-1">
        {error !== undefined && error !== null ? (
          <ErrorState error={error} size="sm" title="Breakdown unavailable" onRetry={onRetry} />
        ) : isLoading ? (
          <div className="space-y-5" role="status" aria-label="Loading health breakdown">
            {[0, 1, 2, 3].map((index) => (
              <div key={index} className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <Skeleton className="h-3 w-28" />
                  <Skeleton className="h-3 w-8" />
                </div>
                <Skeleton className="h-1.5 w-full rounded-full" />
                <Skeleton className="h-2.5 w-3/4" />
              </div>
            ))}
          </div>
        ) : (
          <div className="space-y-4">
            {metrics.map((metric) => (
              <MetricBar key={metric.key} metric={metric} />
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export default HealthBreakdown;
