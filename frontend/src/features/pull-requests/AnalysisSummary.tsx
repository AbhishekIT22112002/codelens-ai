/**
 * The analysis narrative — the same summary CodeLens posts on the pull request.
 *
 * ## Why the Markdown is the primary content
 *
 * `summary_markdown` is what the reviewer already read in the PR comment. Rendering it here,
 * first, and verbatim means the dashboard opens with something familiar rather than a second,
 * subtly different account of the same analysis. `components/common/Markdown` is used rather
 * than a library: the string is model output, and that renderer never produces raw HTML.
 *
 * ## The provenance footer is not trivia
 *
 * Which model ran, how many tokens it cost, how long the pipeline took, and whether any static
 * tool was skipped — those decide how much weight to give everything above. `tools_skipped` in
 * particular is graceful degradation made visible: an analysis that ran without Semgrep is not
 * the same analysis, and hiding that would quietly overstate its coverage.
 */

import {
  BadgeCheck,
  CircleDot,
  Clock,
  Cpu,
  FileText,
  TriangleAlert,
  Wrench,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";

import { ErrorState } from "@/components/common/ErrorState";
import { Markdown } from "@/components/common/Markdown";
import { TimeAgo } from "@/components/common/TimeAgo";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatDuration, formatNumber } from "@/lib/format";
import type { PRAnalysis } from "@/types";

/* -------------------------------------------------------------------------- */
/* Cost formatting                                                            */
/* -------------------------------------------------------------------------- */

/**
 * LLM spend, in the resolution that matters.
 *
 * A per-PR analysis costs cents at most — and nothing at all on the local Ollama provider —
 * so two decimals would print `$0.00` for every real run. Sub-cent amounts get four decimals,
 * and a genuine zero says "free" rather than pretending to be a measurement.
 */
function formatCost(usd: number | undefined): string {
  if (typeof usd !== "number" || !Number.isFinite(usd) || usd === 0) {
    return "no cost";
  }
  return usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`;
}

/** One provenance chip. */
function MetaChip({
  icon: Icon,
  label,
  hint,
}: {
  icon: LucideIcon;
  label: string;
  hint: string;
}): React.JSX.Element {
  return (
    <SimpleTooltip label={hint}>
      <span className="flex cursor-help items-center gap-1.5 whitespace-nowrap text-xs text-muted-foreground">
        <Icon className="size-3.5 shrink-0" aria-hidden="true" />
        {label}
      </span>
    </SimpleTooltip>
  );
}

/* -------------------------------------------------------------------------- */
/* Card                                                                       */
/* -------------------------------------------------------------------------- */

/** Props for {@link AnalysisSummary}. */
export interface AnalysisSummaryProps {
  /** The newest analysis. `null`/`undefined` renders the "never analysed" state. */
  analysis?: PRAnalysis | null;
  /** Render skeletons instead of content. */
  isLoading?: boolean;
  /** A request failure (a 404 from the risk endpoint is not one — pass `null` instead). */
  error?: unknown;
  /** Retry handler for the error state. */
  onRetry?: () => void;
  /** Offered by the "never analysed" state. Omit to render no call to action. */
  onAnalyze?: () => void;
  /** Disables the analyse button and shows its spinner. */
  isAnalyzing?: boolean;
  className?: string;
}

export function AnalysisSummary({
  analysis,
  isLoading = false,
  error,
  onRetry,
  onAnalyze,
  isAnalyzing = false,
  className,
}: AnalysisSummaryProps): React.JSX.Element {
  const summary = analysis?.summary_markdown;
  const hasSummary = typeof summary === "string" && summary.trim() !== "";
  const status = analysis?.status ?? null;
  const toolsSkipped = analysis?.signals?.tools_skipped ?? [];

  return (
    <Card className={className}>
      <CardHeader className="flex-row items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <CardTitle className="flex items-center gap-2">
            <FileText className="size-4 text-muted-foreground" aria-hidden="true" />
            Analysis summary
          </CardTitle>
          <CardDescription>
            The narrative CodeLens posted on this pull request.
          </CardDescription>
        </div>
        {analysis?.completed_at == null ? null : (
          <TimeAgo
            value={analysis.completed_at}
            prefix="Analysed"
            className="shrink-0 whitespace-nowrap text-xs text-muted-foreground"
          />
        )}
      </CardHeader>

      <CardContent className="space-y-4">
        {error !== undefined && error !== null ? (
          <ErrorState
            error={error}
            onRetry={onRetry}
            size="sm"
            description="The analysis summary could not be loaded."
          />
        ) : isLoading ? (
          <div aria-busy="true" className="space-y-2">
            <Skeleton className="h-4 w-40" />
            <Skeleton className="h-3.5 w-full" />
            <Skeleton className="h-3.5 w-full" />
            <Skeleton className="h-3.5 w-3/4" />
            <Skeleton className="h-3.5 w-5/6" />
          </div>
        ) : analysis === null || analysis === undefined ? (
          /* Never analysed — a first-run state, not a failure. */
          <div className="flex flex-col items-start gap-3 rounded-lg border border-dashed border-border bg-muted/20 p-4">
            <div className="space-y-1">
              <p className="text-sm font-medium text-foreground">Not analysed yet</p>
              <p className="text-sm leading-relaxed text-muted-foreground">
                No analysis has run against this head commit. CodeLens analyses a pull request
                automatically when GitHub sends the webhook; you can also run it now.
              </p>
            </div>
            {onAnalyze === undefined ? null : (
              <Button size="sm" onClick={onAnalyze} loading={isAnalyzing}>
                Analyze this pull request
              </Button>
            )}
          </div>
        ) : (
          <>
            {/* Failed run ---------------------------------------------- */}
            {status === "failed" ? (
              <Alert variant="destructive">
                <TriangleAlert className="size-4" aria-hidden="true" />
                <AlertTitle>The analysis failed</AlertTitle>
                <AlertDescription>
                  {analysis.error == null || analysis.error === ""
                    ? "The pipeline stopped before it produced a result. Re-analyzing usually clears a transient failure."
                    : analysis.error}
                </AlertDescription>
              </Alert>
            ) : null}

            {/* Still running ------------------------------------------- */}
            {status === "pending" || status === "running" ? (
              <Alert role="note">
                <CircleDot className="size-4" aria-hidden="true" />
                <AlertTitle>Analysis in progress</AlertTitle>
                <AlertDescription>
                  The summary and findings below are from the previous pass and will be replaced
                  when this run finishes.
                </AlertDescription>
              </Alert>
            ) : null}

            {/* The narrative ------------------------------------------ */}
            {hasSummary ? (
              <Markdown content={summary} size="sm" />
            ) : (
              <p className="rounded-md border border-dashed border-border bg-muted/20 p-3 text-sm text-muted-foreground">
                {status === "completed"
                  ? "This analysis produced no narrative summary. The risk breakdown and findings beside it are still complete."
                  : "No summary has been written for this run yet."}
              </p>
            )}

            {/* Degraded tooling -------------------------------------- */}
            {toolsSkipped.length === 0 ? null : (
              <p className="flex items-start gap-2 rounded-md border border-risk-medium/30 bg-risk-medium/10 p-2.5 text-xs leading-relaxed text-risk-medium">
                <Wrench className="mt-px size-3.5 shrink-0" aria-hidden="true" />
                <span>
                  {`Ran without ${toolsSkipped.join(", ")}. Those checks were unavailable on the worker, so this analysis covers less than a full run.`}
                </span>
              </p>
            )}

            {/* Provenance -------------------------------------------- */}
            <Separator />
            <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
              <MetaChip
                icon={Cpu}
                label={analysis.llm_model == null || analysis.llm_model === "" ? "No model used" : analysis.llm_model}
                hint="The LLM that produced the reasoning pass. Deterministic analysis runs with or without one."
              />
              <MetaChip
                icon={BadgeCheck}
                label={`${formatNumber((analysis.llm_tokens_in ?? 0) + (analysis.llm_tokens_out ?? 0))} tokens · ${formatCost(analysis.llm_cost_usd)}`}
                hint={`${formatNumber(analysis.llm_tokens_in ?? 0)} in, ${formatNumber(analysis.llm_tokens_out ?? 0)} out.`}
              />
              <MetaChip
                icon={Clock}
                label={formatDuration(analysis.duration_ms)}
                hint="Wall-clock time for the whole pipeline: clone, diff, parse, graph, static analysis, risk, reasoning, publish."
              />
              {analysis.findings_count === undefined ? null : (
                <Badge variant="outline" className="ml-auto shrink-0 tabular-nums">
                  {`${formatNumber(analysis.published_findings_count ?? 0)} of ${formatNumber(analysis.findings_count)} posted`}
                </Badge>
              )}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}
AnalysisSummary.displayName = "AnalysisSummary";

export default AnalysisSummary;
