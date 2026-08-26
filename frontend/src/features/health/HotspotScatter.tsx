/**
 * The hotspot quadrant chart: churn against complexity.
 *
 * This is the one picture that ranks refactoring work honestly. Complexity alone flags code
 * that is hard but stable — a parser nobody has touched in two years is not a problem.
 * Churn alone flags code that changes a lot but is trivial. The product of the two is where
 * defects actually land, so the chart plots them on opposite axes and lets the top-right
 * corner name itself.
 *
 * Four channels, all carrying data:
 *
 * | Channel | Field         | Reading                                      |
 * | ------- | ------------- | -------------------------------------------- |
 * | x       | `churn_30d`   | how often it changes                          |
 * | y       | `complexity`  | how hard it is to change safely               |
 * | area    | `fan_in`      | how many symbols depend on it                 |
 * | colour  | `hotspot_score` | the backend's own combined verdict           |
 *
 * The quadrant split is the **mean** of each axis rather than a fixed number, because
 * "high churn" only means anything relative to this repository: 20 commits a month is
 * extraordinary in a stable service and unremarkable in a monolith's core.
 */

import { Flame } from "lucide-react";
import * as React from "react";
import {
  CartesianGrid,
  Cell,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
  ZAxis,
  type TooltipProps,
} from "recharts";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { formatNumber, truncateMiddle } from "@/lib/format";
import { riskColor, riskLevelFromScore } from "@/lib/risk";
import { cn } from "@/lib/utils";
import type { Hotspot } from "@/types";

/* -------------------------------------------------------------------------- */
/* Tokens                                                                     */
/* -------------------------------------------------------------------------- */

/** CSS-variable references, so the plot follows the theme without a re-render. */
const TOKENS = {
  grid: "hsl(var(--border))",
  axis: "hsl(var(--muted-foreground))",
  danger: "hsl(var(--risk-critical))",
  divider: "hsl(var(--muted-foreground))",
} as const;

/** Bubble area range in px², mapped from `fan_in`. */
const BUBBLE_RANGE: [number, number] = [40, 460];

/* -------------------------------------------------------------------------- */
/* Data                                                                       */
/* -------------------------------------------------------------------------- */

/** One plotted file. */
interface ScatterPoint {
  path: string;
  churn: number;
  complexity: number;
  dependents: number;
  score: number;
  loc: number;
  fill: string;
}

interface Layout {
  points: ScatterPoint[];
  /** Vertical split — mean churn. */
  churnMean: number;
  /** Horizontal split — mean complexity. */
  complexityMean: number;
  churnMax: number;
  complexityMax: number;
  /** Files sitting in the top-right quadrant. */
  dangerous: number;
}

function buildLayout(hotspots: readonly Hotspot[]): Layout {
  const points: ScatterPoint[] = hotspots.map((hotspot) => {
    const score = hotspot.hotspot_score ?? 0;
    return {
      path: hotspot.path,
      churn: hotspot.churn_30d ?? 0,
      complexity: hotspot.complexity ?? 0,
      dependents: hotspot.fan_in ?? 0,
      score,
      loc: hotspot.loc ?? 0,
      // The backend already combined these signals into `hotspot_score`; colouring by it
      // keeps the chart and the table telling the same story.
      fill: riskColor(hotspot.risk_level ?? riskLevelFromScore(score)),
    };
  });

  let churnTotal = 0;
  let complexityTotal = 0;
  let churnMax = 0;
  let complexityMax = 0;
  for (const point of points) {
    churnTotal += point.churn;
    complexityTotal += point.complexity;
    churnMax = Math.max(churnMax, point.churn);
    complexityMax = Math.max(complexityMax, point.complexity);
  }

  const count = points.length;
  const churnMean = count === 0 ? 0 : churnTotal / count;
  const complexityMean = count === 0 ? 0 : complexityTotal / count;

  return {
    points,
    churnMean,
    complexityMean,
    churnMax,
    complexityMax,
    dangerous: points.filter(
      (point) => point.churn >= churnMean && point.complexity >= complexityMean,
    ).length,
  };
}

/** Round an axis maximum up so the outermost bubble is not clipped by the plot edge. */
function axisMax(max: number): number {
  if (max <= 0) {
    return 10;
  }
  const padded = max * 1.15;
  const magnitude = Math.pow(10, Math.floor(Math.log10(padded)));
  return Math.ceil(padded / magnitude) * magnitude;
}

/* -------------------------------------------------------------------------- */
/* Tooltip                                                                    */
/* -------------------------------------------------------------------------- */

function HotspotTooltip({
  active,
  payload,
}: TooltipProps<number, string>): React.JSX.Element | null {
  // Recharts types the injected payload loosely; the row it carries is our own point.
  const point = payload?.[0]?.payload as ScatterPoint | undefined;
  if (active !== true || point === undefined) {
    return null;
  }

  const rows: readonly { label: string; value: string }[] = [
    { label: "Complexity", value: formatNumber(point.complexity) },
    { label: "Changes (30d)", value: formatNumber(point.churn) },
    { label: "Dependents", value: formatNumber(point.dependents) },
    { label: "Lines", value: formatNumber(point.loc) },
    { label: "Hotspot score", value: formatNumber(point.score, 0) },
  ];

  return (
    <div className="max-w-xs rounded-md border border-border bg-popover px-2.5 py-2 text-xs shadow-panel">
      <p className="mb-1.5 break-all font-mono text-[11px] font-medium text-popover-foreground">
        {point.path}
      </p>
      <dl className="space-y-0.5">
        {rows.map((row) => (
          <div key={row.label} className="flex items-center justify-between gap-4">
            <dt className="text-muted-foreground">{row.label}</dt>
            <dd className="font-mono tabular-nums text-popover-foreground">{row.value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

export interface HotspotScatterProps {
  /** `GET /repositories/{id}/hotspots`. */
  hotspots: Hotspot[] | undefined;
  /** The hotspot request is in flight and nothing is cached yet. */
  isLoading?: boolean;
  /** Why the hotspots could not be read, if they could not. */
  error?: unknown;
  /** Re-read the hotspot list. */
  onRetry?: () => void;
  /** Plot height in pixels. Default `280`. */
  height?: number;
  className?: string;
}

export function HotspotScatter({
  hotspots,
  isLoading = false,
  error,
  onRetry,
  height = 280,
  className,
}: HotspotScatterProps): React.JSX.Element {
  const layout = React.useMemo(() => buildLayout(hotspots ?? []), [hotspots]);
  const xMax = axisMax(layout.churnMax);
  const yMax = axisMax(layout.complexityMax);

  return (
    <Card className={cn("flex flex-col", className)}>
      <CardHeader className="pb-2">
        <CardTitle className="flex items-center gap-1.5 text-sm">
          <Flame className="size-3.5 text-risk-high" aria-hidden="true" />
          Hotspot quadrants
        </CardTitle>
        <CardDescription>
          Churn against complexity. Bubble area is the number of dependents; colour is the hotspot
          score.
        </CardDescription>
      </CardHeader>

      <CardContent className="flex-1">
        {error !== undefined && error !== null ? (
          <ErrorState error={error} size="sm" title="Hotspots unavailable" onRetry={onRetry} />
        ) : isLoading ? (
          <div role="status" aria-label="Loading hotspot chart">
            <Skeleton className="w-full rounded-md" style={{ height }} />
          </div>
        ) : layout.points.length === 0 ? (
          <EmptyState
            icon={Flame}
            size="sm"
            bordered={false}
            title="No hotspots"
            description="Nothing in this repository combines high complexity with heavy churn."
          />
        ) : (
          <>
            <div style={{ height }}>
              <ResponsiveContainer width="100%" height="100%">
                <ScatterChart margin={{ top: 8, right: 12, bottom: 18, left: -12 }}>
                  <CartesianGrid stroke={TOKENS.grid} strokeDasharray="3 3" />
                  <XAxis
                    type="number"
                    dataKey="churn"
                    name="Changes (30d)"
                    domain={[0, xMax]}
                    allowDecimals={false}
                    tick={{ fill: TOKENS.axis, fontSize: 11 }}
                    stroke={TOKENS.grid}
                    tickLine={false}
                    label={{
                      value: "Changes (30d)",
                      position: "insideBottom",
                      offset: -12,
                      fill: TOKENS.axis,
                      fontSize: 11,
                    }}
                  />
                  <YAxis
                    type="number"
                    dataKey="complexity"
                    name="Complexity"
                    domain={[0, yMax]}
                    allowDecimals={false}
                    tick={{ fill: TOKENS.axis, fontSize: 11 }}
                    stroke={TOKENS.grid}
                    tickLine={false}
                    width={44}
                    label={{
                      value: "Complexity",
                      angle: -90,
                      position: "insideLeft",
                      offset: 22,
                      fill: TOKENS.axis,
                      fontSize: 11,
                    }}
                  />
                  <ZAxis
                    type="number"
                    dataKey="dependents"
                    name="Dependents"
                    range={BUBBLE_RANGE}
                  />

                  {/* The quadrant worth acting on: changes often *and* hard to change. */}
                  <ReferenceArea
                    x1={layout.churnMean}
                    x2={xMax}
                    y1={layout.complexityMean}
                    y2={yMax}
                    fill={TOKENS.danger}
                    fillOpacity={0.07}
                    stroke={TOKENS.danger}
                    strokeOpacity={0.25}
                    strokeDasharray="4 4"
                    label={{
                      value: "REFACTOR FIRST",
                      position: "insideTopRight",
                      fill: TOKENS.danger,
                      fontSize: 10,
                    }}
                  />
                  <ReferenceLine
                    x={layout.churnMean}
                    stroke={TOKENS.divider}
                    strokeOpacity={0.3}
                    strokeDasharray="2 4"
                  />
                  <ReferenceLine
                    y={layout.complexityMean}
                    stroke={TOKENS.divider}
                    strokeOpacity={0.3}
                    strokeDasharray="2 4"
                  />

                  <Tooltip content={<HotspotTooltip />} cursor={{ stroke: TOKENS.grid }} />
                  <Scatter
                    data={layout.points}
                    name="Files"
                    isAnimationActive={false}
                    fillOpacity={0.75}
                  >
                    {layout.points.map((point) => (
                      <Cell key={point.path} fill={point.fill} />
                    ))}
                  </Scatter>
                </ScatterChart>
              </ResponsiveContainer>
            </div>
            <p className="mt-1 text-xs text-muted-foreground">
              {layout.dangerous === 0
                ? "Nothing sits in the refactor-first quadrant."
                : `${formatNumber(layout.dangerous)} of ${formatNumber(layout.points.length)} files are above both averages — churn ≥ ${formatNumber(layout.churnMean, 0)} and complexity ≥ ${formatNumber(layout.complexityMean, 0)}.`}
            </p>
            <ul className="sr-only">
              {layout.points.map((point) => (
                <li key={point.path}>
                  {truncateMiddle(point.path, 80)}: complexity {formatNumber(point.complexity)},{" "}
                  {formatNumber(point.churn)} changes in 30 days, {formatNumber(point.dependents)}{" "}
                  dependents, hotspot score {formatNumber(point.score, 0)}.
                </li>
              ))}
            </ul>
          </>
        )}
      </CardContent>
    </Card>
  );
}

export default HotspotScatter;
