import * as React from "react";

import { Badge } from "@/components/ui/badge";
import type { RiskLevelValue } from "@/lib/constants";
import { formatNumber } from "@/lib/format";
import { riskBadgeClass, riskLevelFromScore, riskTone } from "@/lib/risk";
import { cn } from "@/lib/utils";

/**
 * The risk chip: `HIGH · 76`.
 *
 * One rule this component exists to enforce: **the frontend never re-scores anything.** The
 * band comes from the API's `risk_level` when it is present, and only falls back to
 * `riskLevelFromScore` — which mirrors `app/services/risk/weights.py::level_for_score`
 * exactly — when it is not. A badge that disagreed with the GitHub check run would undermine
 * the whole product.
 *
 * `risk_score` and `risk_level` are both nullable until an analysis has run, which is a
 * normal state: with neither, the badge says so rather than implying "low".
 *
 * @example
 * <RiskBadge level={pr.risk_level} score={pr.risk_score} />
 * <RiskBadge score={87} size="lg" showDot />
 */
export interface RiskBadgeProps extends Omit<React.HTMLAttributes<HTMLSpanElement>, "children"> {
  /** `risk_level` from the API. Derived from `score` when omitted. */
  level?: RiskLevelValue | string | null;
  /** `0..100` risk score. Rendered after the label when present. */
  score?: number | null;
  /** Chip scale. `sm` for table rows, `lg` for a page header. Default `md`. */
  size?: "sm" | "md" | "lg";
  /** Render the numeric score beside the label. Default `true` when a score is given. */
  showScore?: boolean;
  /** Prefix with a solid status dot — reads well in a dense table. Default `false`. */
  showDot?: boolean;
  /** Label when neither a level nor a score is available. */
  unscoredLabel?: string;
}

const SIZE_CLASSES: Record<"sm" | "md" | "lg", string> = {
  sm: "px-1.5 py-0 text-[10px]",
  md: "",
  lg: "gap-1.5 px-2 py-1 text-sm",
};

const DOT_CLASSES: Record<"sm" | "md" | "lg", string> = {
  sm: "size-1",
  md: "size-1.5",
  lg: "size-2",
};

export const RiskBadge = React.forwardRef<HTMLSpanElement, RiskBadgeProps>(
  (
    {
      level,
      score,
      size = "md",
      showScore,
      showDot = false,
      unscoredLabel = "Not scored",
      className,
      ...props
    },
    ref,
  ) => {
    const hasScore = typeof score === "number" && Number.isFinite(score);
    const hasLevel = typeof level === "string" && level !== "";

    // Nothing has been analysed yet. Saying "Low" here would be a lie that reads as a pass.
    if (!hasLevel && !hasScore) {
      return (
        <Badge
          ref={ref}
          variant="outline"
          className={cn("text-muted-foreground", SIZE_CLASSES[size], className)}
          {...props}
        >
          <span className="sr-only">Risk: </span>
          {unscoredLabel}
        </Badge>
      );
    }

    // `riskTone` and `riskBadgeClass` narrow an arbitrary string themselves, so an
    // unrecognised `risk_level` from a newer API degrades to the low ramp rather than
    // rendering an unstyled chip.
    const resolvedLevel = hasLevel ? level : riskLevelFromScore(score);
    const tone = riskTone(resolvedLevel);
    const withScore = showScore ?? hasScore;

    return (
      <Badge
        ref={ref}
        variant="outline"
        className={cn(riskBadgeClass(resolvedLevel), SIZE_CLASSES[size], className)}
        {...props}
      >
        {showDot ? (
          <span aria-hidden="true" className={cn("rounded-full", tone.dot, DOT_CLASSES[size])} />
        ) : null}
        <span className="sr-only">Risk: </span>
        <span className="font-semibold uppercase tracking-wide">{tone.label}</span>
        {withScore && hasScore ? (
          <>
            <span aria-hidden="true" className="opacity-40">
              ·
            </span>
            <span className="tabular-nums">{formatNumber(score)}</span>
            <span className="sr-only"> out of 100</span>
          </>
        ) : null}
      </Badge>
    );
  },
);
RiskBadge.displayName = "RiskBadge";
