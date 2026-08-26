/**
 * The explainable risk score: six weighted components, each with the server's own rationale.
 *
 * ## This card is the product's argument
 *
 * A number without a decomposition is an opinion. `RiskBreakdown` carries a `0..100`
 * sub-score per component, the `weights` that were actually applied to *this* pull request
 * (a repository can point at its own risk profile, so they are not necessarily the defaults),
 * a one-line `explanations` entry per component, and the `total`. All four are rendered — the
 * bar shows the sub-score, the chip shows the weight, and the figure beside it shows what
 * that component contributed to the total.
 *
 * Contribution is `sub_score * weight`, and the six contributions sum to the total by
 * construction. It is computed here rather than requested because it is arithmetic on two
 * numbers the server already sent, not a second opinion about the score: the frontend never
 * re-scores anything (see `lib/risk.ts`), and the ring reads `risk_level` from the API
 * whenever it is present.
 *
 * ## The ML figure is quarantined
 *
 * `ml_defect_probability` is a model's prediction, on a different scale (`0..1`), from a
 * different pipeline, and it is *not* an input to the deterministic score. Mixing it into the
 * bars would make the sum lie, so it sits below a rule, labelled as a prediction, with the
 * score it does not affect named explicitly.
 */

import { Brain, Info, TriangleAlert } from "lucide-react";
import * as React from "react";

import { ErrorState } from "@/components/common/ErrorState";
import { ScoreRing } from "@/components/common/ScoreRing";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Progress } from "@/components/ui/progress";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { RISK_FACTORS, type RiskFactorKey } from "@/lib/constants";
import { formatNumber, formatPercent } from "@/lib/format";
import { clampScore, riskColor, riskLevelFromScore, toRiskLevel } from "@/lib/risk";
import type { PRAnalysis, RiskBreakdown } from "@/types";

/* -------------------------------------------------------------------------- */
/* Component rows                                                             */
/* -------------------------------------------------------------------------- */

interface FactorRow {
  readonly key: RiskFactorKey;
  readonly label: string;
  /** The `0..100` sub-score. */
  readonly score: number;
  /** The weight applied to this pull request, or `null` when the server sent none. */
  readonly weight: number | null;
  /** `score * weight`, or `null` without a weight. */
  readonly contribution: number | null;
  /** The server's one-line rationale, or `null`. */
  readonly explanation: string | null;
}

/**
 * Read the six components out of a breakdown.
 *
 * Every field is optional in the wire format — `pr_analyses.risk_breakdown` holds `{}` until
 * the engine has run — so each is defaulted to `0` and the weight to `null` rather than to a
 * guess. `RISK_FACTORS` fixes the order, which is the order the weights descend in.
 */
function factorRows(breakdown: RiskBreakdown | undefined): FactorRow[] {
  const weights = breakdown?.weights;
  const explanations = breakdown?.explanations;

  return RISK_FACTORS.map((factor) => {
    const score = clampScore(breakdown?.[factor.key]);
    const rawWeight = weights?.[factor.key];
    const weight =
      typeof rawWeight === "number" && Number.isFinite(rawWeight) ? rawWeight : null;
    const explanation = explanations?.[factor.key];

    return {
      key: factor.key,
      label: factor.label,
      score,
      weight,
      contribution: weight === null ? null : score * weight,
      explanation:
        typeof explanation === "string" && explanation.trim() !== "" ? explanation : null,
    };
  });
}

/** One weighted component: bar, weight chip, contribution, and the server's rationale. */
function FactorBar({ row }: { row: FactorRow }): React.JSX.Element {
  const level = riskLevelFromScore(row.score);
  const labelId = `risk-factor-${row.key}`;

  return (
    <li className="space-y-1.5">
      <div className="flex items-baseline justify-between gap-3">
        <span id={labelId} className="text-sm font-medium text-foreground">
          {row.label}
        </span>
        <span className="flex shrink-0 items-baseline gap-2 font-mono text-xs tabular-nums">
          <SimpleTooltip
            label={
              row.weight === null
                ? "This pull request's analysis did not report a weight for this component."
                : `Weight applied to this pull request: ${formatPercent(row.weight, 1)}`
            }
          >
            <span className="cursor-help rounded border border-border bg-muted/60 px-1 py-px text-[10px] text-muted-foreground">
              {row.weight === null ? "no weight" : formatPercent(row.weight)}
            </span>
          </SimpleTooltip>
          <span className="text-muted-foreground">{formatNumber(row.score, 0)}</span>
        </span>
      </div>

      <Progress
        value={row.score}
        aria-labelledby={labelId}
        color={riskColor(level)}
        className="h-1.5"
      />

      <div className="flex items-start justify-between gap-3">
        <p className="min-w-0 flex-1 text-xs leading-relaxed text-muted-foreground">
          {row.explanation ?? "No rationale was recorded for this component."}
        </p>
        {row.contribution === null ? null : (
          <SimpleTooltip label="Contribution to the total score (sub-score multiplied by weight).">
            <span className="shrink-0 cursor-help font-mono text-xs tabular-nums text-muted-foreground">
              {`+${formatNumber(row.contribution, 1)}`}
            </span>
          </SimpleTooltip>
        )}
      </div>
    </li>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link RiskBreakdownCard}. */
export interface RiskBreakdownCardProps {
  /** The newest analysis. `null`/`undefined` renders the "not analysed" state. */
  analysis?: PRAnalysis | null;
  /** Render skeletons instead of content. */
  isLoading?: boolean;
  /**
   * A request failure. A 404 is *not* one — the risk endpoint answers 404 until an analysis
   * has run, and the caller should pass `null` in that case so this card shows its
   * "not analysed yet" state instead of an error.
   */
  error?: unknown;
  /** Retry handler for the error state. */
  onRetry?: () => void;
  className?: string;
}

export function RiskBreakdownCard({
  analysis,
  isLoading = false,
  error,
  onRetry,
  className,
}: RiskBreakdownCardProps): React.JSX.Element {
  const breakdown = analysis?.risk_breakdown;
  const rows = React.useMemo(() => factorRows(breakdown), [breakdown]);

  /* Total: prefer the analysis column, fall back to the breakdown's own copy. Both are
     produced by the same engine run, so they agree; the column is simply the canonical one. */
  const total =
    typeof analysis?.risk_score === "number"
      ? analysis.risk_score
      : typeof breakdown?.total === "number"
        ? breakdown.total
        : null;
  const level = toRiskLevel(analysis?.risk_level ?? breakdown?.level ?? null);
  const hasScore = total !== null;
  const weightSum = rows.reduce((sum, row) => sum + (row.weight ?? 0), 0);
  const mlProbability = analysis?.ml_defect_probability;

  return (
    <Card className={className}>
      <CardHeader>
        <CardTitle>Risk breakdown</CardTitle>
        <CardDescription>
          Six weighted components, scored deterministically from the diff and the dependency
          graph.
        </CardDescription>
      </CardHeader>

      <CardContent className="space-y-5">
        {error !== undefined && error !== null ? (
          <ErrorState
            error={error}
            onRetry={onRetry}
            size="sm"
            description="The risk breakdown could not be loaded."
          />
        ) : isLoading ? (
          <div aria-busy="true" className="space-y-5">
            <div className="flex items-center gap-4">
              <Skeleton className="size-[104px] rounded-full" />
              <div className="flex-1 space-y-2">
                <Skeleton className="h-4 w-24" />
                <Skeleton className="h-3 w-40" />
              </div>
            </div>
            <div className="space-y-4">
              {RISK_FACTORS.map((factor) => (
                <div key={factor.key} className="space-y-2">
                  <Skeleton className="h-3.5 w-36" />
                  <Skeleton className="h-1.5 w-full" />
                  <Skeleton className="h-3 w-2/3" />
                </div>
              ))}
            </div>
          </div>
        ) : (
          <>
            {/* Total ----------------------------------------------------- */}
            <div className="flex items-center gap-5">
              <ScoreRing
                value={total}
                level={hasScore ? level : null}
                polarity="higher-is-worse"
                size="lg"
                label="Risk"
                ariaLabel="Total risk score out of 100"
              />
              <div className="min-w-0 space-y-1">
                <p className="text-sm text-muted-foreground">
                  {hasScore ? (
                    <>
                      <span className="font-medium text-foreground">
                        {formatNumber(total, 0)}
                      </span>
                      {" / 100 · "}
                      <span className="font-medium uppercase text-foreground">{level}</span>
                    </>
                  ) : (
                    "Not scored yet."
                  )}
                </p>
                <p className="text-xs leading-relaxed text-muted-foreground">
                  {hasScore
                    ? "The total is the weighted sum of the six components below. Bands: 0–30 low, 31–60 medium, 61–80 high, 81–100 critical."
                    : "The risk engine has not run for this head commit yet. Re-analyze the pull request to produce a score."}
                </p>
              </div>
            </div>

            {/* Components ---------------------------------------------- */}
            <ul className="space-y-4">
              {rows.map((row) => (
                <FactorBar key={row.key} row={row} />
              ))}
            </ul>

            {/* Weights that do not sum to 1 are worth saying out loud --- */}
            {weightSum > 0 && Math.abs(weightSum - 1) > 0.01 ? (
              <p className="flex items-start gap-2 rounded-md border border-risk-medium/30 bg-risk-medium/10 p-2.5 text-xs text-risk-medium">
                <TriangleAlert className="mt-px size-3.5 shrink-0" aria-hidden="true" />
                <span>
                  {`The reported weights sum to ${formatPercent(weightSum, 1)}, not 100%. The contributions below add up to the total the server sent, not to a normalised score.`}
                </span>
              </p>
            ) : null}

            {/* ML prediction ------------------------------------------- */}
            {typeof mlProbability === "number" ? (
              <>
                <Separator />
                <div className="space-y-2">
                  <div className="flex items-baseline justify-between gap-3">
                    <span className="flex flex-wrap items-center gap-1.5 text-sm font-medium text-foreground">
                      <Brain className="size-3.5 text-chart-4" aria-hidden="true" />
                      ML defect probability
                      <Badge variant="outline" className="border-chart-4/30 bg-chart-4/10 text-chart-4">
                        Prediction
                      </Badge>
                    </span>
                    <span className="font-mono text-sm tabular-nums text-foreground">
                      {formatPercent(mlProbability, 1)}
                    </span>
                  </div>
                  <Progress
                    value={clampScore(mlProbability * 100)}
                    aria-label="Machine-learning defect probability"
                    color={riskColor(riskLevelFromScore(mlProbability * 100))}
                    className="h-1.5"
                  />
                  <p className="flex items-start gap-2 text-xs leading-relaxed text-muted-foreground">
                    <Info className="mt-px size-3.5 shrink-0" aria-hidden="true" />
                    <span>
                      A <span className="font-medium text-foreground">prediction</span> from the
                      historical-defect model, not part of the deterministic score above. It is
                      reported alongside the breakdown for comparison and contributes{" "}
                      <span className="font-medium text-foreground">nothing</span> to the{" "}
                      {hasScore ? formatNumber(total, 0) : "total"} risk score.
                    </span>
                  </p>
                </div>
              </>
            ) : null}
          </>
        )}
      </CardContent>
    </Card>
  );
}
RiskBreakdownCard.displayName = "RiskBreakdownCard";

export default RiskBreakdownCard;
