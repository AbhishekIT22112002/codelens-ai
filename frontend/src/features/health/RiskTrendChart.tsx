/**
 * The health/risk trend, from `RepositoryHealth.trend`.
 *
 * Two lines on one 0..100 axis, because they answer the same question from opposite ends:
 * health should climb, risk should not. A shared axis makes the crossing points readable,
 * and a reference line at the HIGH boundary (`RISK_THRESHOLDS.medium`, i.e. 60 — above it
 * the backend calls a score HIGH) turns "risk went up" into "risk went up *past the line*".
 *
 * ## Theme
 *
 * Every colour is an `hsl(var(--token))` string rather than a hex value, so the chart
 * repaints itself when the `.dark` class flips — no re-render, no `getComputedStyle`, and
 * one source of truth with the rest of the design system. Recharts writes them straight
 * into SVG presentation attributes, which resolve CSS custom properties.
 *
 * ## Sparse series
 *
 * A trend with one sample is not a line; `dot` stays visible so a single point still shows.
 * An empty `trend` is the first-run state and renders an empty state, not an axis with
 * nothing on it.
 */

import { Activity, TrendingDown, TrendingUp } from "lucide-react";
import * as React from "react";
import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
  type TooltipProps,
} from "recharts";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { formatDate, formatDateTime, formatNumber } from "@/lib/format";
import { RISK_THRESHOLDS } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { HealthPoint } from "@/types";

/* -------------------------------------------------------------------------- */
/* Tokens                                                                     */
/* -------------------------------------------------------------------------- */

/**
 * Chart colours as CSS-variable references.
 *
 * Health uses the primary chart ramp and risk uses the risk ramp, which keeps them
 * distinguishable by hue *and* by role — the same red a HIGH badge uses is the red on this
 * line, so the two surfaces never disagree.
 */
const TOKENS = {
  health: "hsl(var(--chart-1))",
  risk: "hsl(var(--risk-high))",
  grid: "hsl(var(--border))",
  axis: "hsl(var(--muted-foreground))",
  threshold: "hsl(var(--risk-critical))",
} as const;

/* -------------------------------------------------------------------------- */
/* Data                                                                      */
/* -------------------------------------------------------------------------- */

/** One plotted sample. `null` scores leave a gap rather than dropping the line to zero. */
interface TrendPoint {
  ts: number;
  label: string;
  full: string;
  health: number | null;
  risk: number | null;
  prs: number;
}

function toPoints(trend: readonly HealthPoint[]): TrendPoint[] {
  return trend
    .map((point) => {
      const ts = new Date(point.date).getTime();
      return {
        ts: Number.isFinite(ts) ? ts : 0,
        label: formatDate(point.date, "d MMM"),
        full: formatDateTime(point.date),
        health: typeof point.health_score === "number" ? point.health_score : null,
        risk: typeof point.risk_score === "number" ? point.risk_score : null,
        prs: point.pr_count ?? 0,
      };
    })
    .sort((left, right) => left.ts - right.ts);
}

/** Signed change in risk between the first and last sample that has one. */
function riskDelta(points: readonly TrendPoint[]): number | null {
  const scored = points.filter(
    (point): point is TrendPoint & { risk: number } => point.risk !== null,
  );
  const first = scored[0];
  const last = scored[scored.length - 1];
  if (first === undefined || last === undefined || first === last) {
    return null;
  }
  return last.risk - first.risk;
}

/* -------------------------------------------------------------------------- */
/* Tooltip                                                                    */
/* -------------------------------------------------------------------------- */

function TrendTooltip({ active, payload }: TooltipProps<number, string>): React.JSX.Element | null {
  // Recharts types the injected payload loosely; the row it carries is our own point.
  const point = payload?.[0]?.payload as TrendPoint | undefined;
  if (active !== true || point === undefined) {
    return null;
  }

  return (
    <div className="rounded-md border border-border bg-popover px-2.5 py-2 text-xs shadow-panel">
      <p className="mb-1 font-medium text-popover-foreground">{point.full}</p>
      <dl className="space-y-0.5">
        <div className="flex items-center justify-between gap-4">
          <dt className="flex items-center gap-1.5 text-muted-foreground">
            <span
              aria-hidden="true"
              className="size-1.5 rounded-full"
              style={{ backgroundColor: TOKENS.health }}
            />
            Health
          </dt>
          <dd className="font-mono tabular-nums text-popover-foreground">
            {formatNumber(point.health, 0)}
          </dd>
        </div>
        <div className="flex items-center justify-between gap-4">
          <dt className="flex items-center gap-1.5 text-muted-foreground">
            <span
              aria-hidden="true"
              className="size-1.5 rounded-full"
              style={{ backgroundColor: TOKENS.risk }}
            />
            Risk
          </dt>
          <dd className="font-mono tabular-nums text-popover-foreground">
            {formatNumber(point.risk, 0)}
          </dd>
        </div>
        <div className="flex items-center justify-between gap-4">
          <dt className="text-muted-foreground">Pull requests</dt>
          <dd className="font-mono tabular-nums text-popover-foreground">
            {formatNumber(point.prs)}
          </dd>
        </div>
      </dl>
    </div>
  );
}

/** Legend swatch plus label, rendered as DOM so it inherits the type scale. */
function LegendKey({ color, children }: { color: string; children: string }): React.JSX.Element {
  return (
    <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
      <span
        aria-hidden="true"
        className="h-0.5 w-3 rounded-full"
        style={{ backgroundColor: color }}
      />
      {children}
    </span>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

export interface RiskTrendChartProps {
  /** `RepositoryHealth.trend`, in any order — the chart sorts by date itself. */
  trend: HealthPoint[] | undefined;
  /** The health request is in flight and nothing is cached yet. */
  isLoading?: boolean;
  /** Why the trend could not be read, if it could not. */
  error?: unknown;
  /** Re-read the health payload. */
  onRetry?: () => void;
  /** Plot height in pixels. Default `240`. */
  height?: number;
  /** Draw the health line alongside risk. Default `true`. */
  showHealth?: boolean;
  className?: string;
}

export function RiskTrendChart({
  trend,
  isLoading = false,
  error,
  onRetry,
  height = 240,
  showHealth = true,
  className,
}: RiskTrendChartProps): React.JSX.Element {
  const points = React.useMemo(() => toPoints(trend ?? []), [trend]);
  const delta = React.useMemo(() => riskDelta(points), [points]);

  const DeltaIcon = delta === null ? Activity : delta > 0 ? TrendingUp : TrendingDown;
  const deltaTone =
    delta === null || delta === 0
      ? "text-muted-foreground"
      : delta > 0
        ? "text-risk-high"
        : "text-risk-low";

  return (
    <Card className={cn("flex flex-col", className)}>
      <CardHeader className="flex-row items-start justify-between gap-4 space-y-0 pb-2">
        <div className="min-w-0 space-y-1">
          <CardTitle className="text-sm">Risk trend</CardTitle>
          <CardDescription>
            Health and risk per indexed snapshot, on a shared 0&ndash;100 scale.
          </CardDescription>
        </div>
        <div className="flex shrink-0 items-center gap-3">
          {showHealth ? <LegendKey color={TOKENS.health}>Health</LegendKey> : null}
          <LegendKey color={TOKENS.risk}>Risk</LegendKey>
          {delta === null ? null : (
            <span className={cn("flex items-center gap-1 text-xs tabular-nums", deltaTone)}>
              <DeltaIcon className="size-3.5" aria-hidden="true" />
              {delta > 0 ? "+" : ""}
              {formatNumber(delta, 0)}
              <span className="sr-only"> change in risk across the series</span>
            </span>
          )}
        </div>
      </CardHeader>

      <CardContent className="flex-1">
        {error !== undefined && error !== null ? (
          <ErrorState error={error} size="sm" title="Trend unavailable" onRetry={onRetry} />
        ) : isLoading ? (
          <div role="status" aria-label="Loading risk trend" className="space-y-2">
            <Skeleton className="w-full rounded-md" style={{ height }} />
          </div>
        ) : points.length === 0 ? (
          <EmptyState
            icon={Activity}
            size="sm"
            bordered={false}
            title="No history yet"
            description="A trend appears once this repository has been indexed more than once."
          />
        ) : (
          <div style={{ height }}>
            <ResponsiveContainer width="100%" height="100%">
              <LineChart data={points} margin={{ top: 8, right: 8, bottom: 0, left: -16 }}>
                <CartesianGrid stroke={TOKENS.grid} strokeDasharray="3 3" vertical={false} />
                <XAxis
                  dataKey="label"
                  tick={{ fill: TOKENS.axis, fontSize: 11 }}
                  stroke={TOKENS.grid}
                  tickLine={false}
                  interval="preserveStartEnd"
                  minTickGap={24}
                />
                <YAxis
                  domain={[0, 100]}
                  ticks={[0, 25, 50, 75, 100]}
                  tick={{ fill: TOKENS.axis, fontSize: 11 }}
                  stroke={TOKENS.grid}
                  tickLine={false}
                  width={40}
                />
                <ReferenceLine
                  y={RISK_THRESHOLDS.medium}
                  stroke={TOKENS.threshold}
                  strokeDasharray="4 4"
                  strokeOpacity={0.6}
                  label={{
                    value: "HIGH",
                    position: "insideTopRight",
                    fill: TOKENS.threshold,
                    fontSize: 10,
                  }}
                />
                <Tooltip content={<TrendTooltip />} cursor={{ stroke: TOKENS.grid }} />
                {showHealth ? (
                  <Line
                    type="monotone"
                    dataKey="health"
                    name="Health"
                    stroke={TOKENS.health}
                    strokeWidth={2}
                    dot={{ r: 2, strokeWidth: 0, fill: TOKENS.health }}
                    activeDot={{ r: 4 }}
                    connectNulls
                    isAnimationActive={false}
                  />
                ) : null}
                <Line
                  type="monotone"
                  dataKey="risk"
                  name="Risk"
                  stroke={TOKENS.risk}
                  strokeWidth={2}
                  dot={{ r: 2, strokeWidth: 0, fill: TOKENS.risk }}
                  activeDot={{ r: 4 }}
                  connectNulls
                  isAnimationActive={false}
                />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
      </CardContent>
    </Card>
  );
}

export default RiskTrendChart;
