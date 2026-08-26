import * as React from "react";

import { Badge } from "@/components/ui/badge";
import type { SeverityValue } from "@/lib/constants";
import { formatPercent } from "@/lib/format";
import { isHighConfidence, severityTone, toSeverity } from "@/lib/risk";
import { cn } from "@/lib/utils";

/**
 * The finding severity chip: `🔴 HIGH · 82%`.
 *
 * ## Why the emoji map is local
 *
 * A reviewer meets a finding on the GitHub PR first — the dashboard is the second place they
 * see it. So the vocabulary here is deliberately the *comment* vocabulary, copied from
 * `backend/app/services/github/markdown.py::SEVERITY_EMOJI`:
 *
 * | Severity | Emoji |
 * | -------- | ----- |
 * | critical | 🚨    |
 * | high     | 🔴    |
 * | medium   | 🟡    |
 * | low      | 🔵    |
 * | info     | ⚪    |
 *
 * `SEVERITY_EMOJI` in `@/lib/constants` is a *different* ramp (green → orange → red). It is
 * left alone rather than edited, because it may already be in use elsewhere — but it must
 * not be used here: two emoji vocabularies for one severity would make the dashboard and the
 * PR comment look like they disagree.
 *
 * ## The 0.7 gate
 *
 * Findings below `min_confidence: 0.7` are never commented on the PR. Showing them is the
 * whole reason this surface exists separately from GitHub, so they are marked rather than
 * hidden: a dashed border means "the gate dropped this one".
 *
 * @example
 * <SeverityBadge severity={finding.severity} confidence={finding.confidence} />
 * <SeverityBadge severity="critical" size="sm" showConfidence={false} />
 */
export interface SeverityBadgeProps
  extends Omit<React.HTMLAttributes<HTMLSpanElement>, "children"> {
  /** `severity` from the API. Unknown values degrade to `info`. */
  severity: SeverityValue | string | null | undefined;
  /** `0..1` confidence. Rendered as a percentage, and compared against the 0.7 gate. */
  confidence?: number | null;
  /** Chip scale. Default `md`. */
  size?: "sm" | "md" | "lg";
  /** Lead with the PR-comment emoji. Default `true`. */
  showEmoji?: boolean;
  /** Render the confidence percentage. Default `true` when a confidence is given. */
  showConfidence?: boolean;
  /** Render the severity word. Set `false` for an emoji-only chip. Default `true`. */
  showLabel?: boolean;
  /**
   * Confidence at or above which a finding is published, matching the server's
   * `finding_confidence_threshold`. Default `0.7`.
   */
  confidenceThreshold?: number;
}

/**
 * Emoji per severity, mirroring the backend's PR-comment renderer exactly.
 *
 * Local by design — see the component docstring.
 */
const COMMENT_SEVERITY_EMOJI: Record<SeverityValue, string> = {
  critical: "🚨",
  high: "🔴",
  medium: "🟡",
  low: "🔵",
  info: "⚪",
};

const SIZE_CLASSES: Record<"sm" | "md" | "lg", string> = {
  sm: "px-1.5 py-0 text-[10px]",
  md: "",
  lg: "gap-1.5 px-2 py-1 text-sm",
};

export const SeverityBadge = React.forwardRef<HTMLSpanElement, SeverityBadgeProps>(
  (
    {
      severity,
      confidence,
      size = "md",
      showEmoji = true,
      showConfidence,
      showLabel = true,
      confidenceThreshold = 0.7,
      className,
      ...props
    },
    ref,
  ) => {
    const resolved = toSeverity(severity);
    const tone = severityTone(resolved);
    const hasConfidence = typeof confidence === "number" && Number.isFinite(confidence);
    const withConfidence = (showConfidence ?? hasConfidence) && hasConfidence;
    // Only meaningful when a confidence is actually reported; a finding with no confidence
    // is not "below the gate", it is simply unscored.
    const belowGate = hasConfidence && !isHighConfidence(confidence, confidenceThreshold);

    return (
      <Badge
        ref={ref}
        variant="outline"
        className={cn(
          tone.badge,
          SIZE_CLASSES[size],
          belowGate && "border-dashed opacity-80",
          className,
        )}
        {...props}
      >
        {showEmoji ? (
          <span aria-hidden="true" className="leading-none">
            {COMMENT_SEVERITY_EMOJI[resolved]}
          </span>
        ) : null}
        <span className="sr-only">Severity: </span>
        {showLabel ? (
          <span className="font-semibold uppercase tracking-wide">{tone.label}</span>
        ) : (
          <span className="sr-only">{tone.label}</span>
        )}
        {withConfidence ? (
          <>
            <span aria-hidden="true" className="opacity-40">
              ·
            </span>
            <span className="sr-only">confidence </span>
            <span className="tabular-nums">{formatPercent(confidence)}</span>
          </>
        ) : null}
        {belowGate ? (
          <span className="sr-only">
            {" "}
            (below the {formatPercent(confidenceThreshold)} publishing threshold, so this was
            not commented on the pull request)
          </span>
        ) : null}
      </Badge>
    );
  },
);
SeverityBadge.displayName = "SeverityBadge";
