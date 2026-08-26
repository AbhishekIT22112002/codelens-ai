import * as React from "react";
import { ArrowDown, ArrowUp, Info, Minus, type LucideIcon } from "lucide-react";

import { Card } from "@/components/ui/card";
import { formatNumber, formatPercent } from "@/lib/format";
import { cn } from "@/lib/utils";

/**
 * The dashboard metric tile: one label, one figure, an optional movement.
 *
 * ## Delta polarity
 *
 * A delta is coloured by whether it is *good news*, not by its sign. `deltaPolarity` says
 * which direction that is: `"higher-is-better"` for a health score or a test count,
 * `"lower-is-worse"`… does not exist — use `"lower-is-better"` for open findings, risk, or
 * time-to-analyse, where a fall is the improvement.
 *
 * ## The hint
 *
 * A plain `title` attribute plus screen-reader text rather than a Radix tooltip, so a tile
 * works anywhere — including a page mounted outside the app shell, which is where
 * `TooltipProvider` lives.
 *
 * @example
 * <StatCard label="Open pull requests" value={formatNumber(repo.open_pr_count)} icon={GitPullRequest} />
 * <StatCard
 *   label="Median risk"
 *   value={formatNumber(median)}
 *   delta={-6}
 *   deltaPolarity="lower-is-better"
 *   deltaLabel="vs last week"
 *   hint="Median risk score across pull requests analysed in the last 30 days."
 * />
 */
export interface StatCardProps extends Omit<React.HTMLAttributes<HTMLDivElement>, "children"> {
  /** What the figure measures. Kept short — this is a tile, not a sentence. */
  label: string;
  /**
   * The figure. Pass a **formatted** node: every number in this app goes through
   * `lib/format` so thousands separators and `—` placeholders stay consistent.
   */
  value: React.ReactNode;
  /** Change since the comparison period. `0` renders as "no change". */
  delta?: number | null;
  /** Which direction of `delta` is an improvement. Default `"higher-is-better"`. */
  deltaPolarity?: "higher-is-better" | "lower-is-better";
  /** `"percent"` treats `delta` as a ratio (`0.12` → `12%`). Default `"number"`. */
  deltaFormat?: "number" | "percent";
  /** What the delta is measured against, e.g. `"vs last week"`. */
  deltaLabel?: string;
  /** Icon for the top-right corner. */
  icon?: LucideIcon;
  /** One sentence explaining how the figure is derived. Shown on hover and to readers. */
  hint?: string;
  /** Small line under the figure, e.g. a secondary breakdown. */
  caption?: React.ReactNode;
  /** Trailing content, e.g. a sparkline. Rendered below everything else. */
  footer?: React.ReactNode;
  /** Reduce the padding, for a tile in a sidebar. Default `false`. */
  compact?: boolean;
}

export const StatCard = React.forwardRef<HTMLDivElement, StatCardProps>(
  (
    {
      label,
      value,
      delta,
      deltaPolarity = "higher-is-better",
      deltaFormat = "number",
      deltaLabel,
      icon: Icon,
      hint,
      caption,
      footer,
      compact = false,
      className,
      ...props
    },
    ref,
  ) => {
    const hasDelta = typeof delta === "number" && Number.isFinite(delta);
    const direction = hasDelta ? Math.sign(delta) : 0;
    const isImprovement =
      direction === 0
        ? null
        : deltaPolarity === "higher-is-better"
          ? direction > 0
          : direction < 0;

    const DeltaIcon = direction > 0 ? ArrowUp : direction < 0 ? ArrowDown : Minus;
    const deltaMagnitude = hasDelta ? Math.abs(delta) : 0;
    const deltaText = hasDelta
      ? deltaFormat === "percent"
        ? formatPercent(deltaMagnitude, deltaMagnitude < 0.1 ? 1 : 0)
        : formatNumber(deltaMagnitude)
      : "";
    const deltaSign = direction > 0 ? "+" : direction < 0 ? "-" : "";

    return (
      <Card
        ref={ref}
        className={cn("flex flex-col gap-2", compact ? "p-3" : "p-4", className)}
        {...props}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="flex min-w-0 items-center gap-1">
            <span className="truncate text-xs font-medium uppercase tracking-wide text-muted-foreground">
              {label}
            </span>
            {hint !== undefined && hint !== "" ? (
              <>
                <button
                  type="button"
                  // Not a tooltip trigger: a native title needs no provider, and the text is
                  // repeated in the sr-only span below so it is never hover-only.
                  title={hint}
                  aria-label={`About ${label}`}
                  className="shrink-0 rounded text-muted-foreground/70 transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
                >
                  <Info aria-hidden="true" className="size-3" />
                </button>
                <span className="sr-only">{hint}</span>
              </>
            ) : null}
          </div>
          {Icon !== undefined ? (
            <Icon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground/60" />
          ) : null}
        </div>

        <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
          <span
            className={cn(
              "font-semibold leading-none tabular-nums text-foreground",
              compact ? "text-xl" : "text-2xl",
            )}
          >
            {value}
          </span>
          {hasDelta ? (
            <span
              className={cn(
                "inline-flex items-center gap-0.5 text-xs font-medium tabular-nums",
                isImprovement === null
                  ? "text-muted-foreground"
                  : isImprovement
                    ? "text-risk-low"
                    : "text-risk-critical",
              )}
            >
              <DeltaIcon aria-hidden="true" className="size-3" />
              <span>
                {deltaSign}
                {deltaText}
              </span>
              <span className="sr-only">
                {isImprovement === null
                  ? " no change"
                  : isImprovement
                    ? " improvement"
                    : " regression"}
              </span>
            </span>
          ) : null}
          {deltaLabel !== undefined && hasDelta ? (
            <span className="text-xs text-muted-foreground">{deltaLabel}</span>
          ) : null}
        </div>

        {caption !== undefined ? (
          <p className="text-xs leading-snug text-muted-foreground">{caption}</p>
        ) : null}
        {footer !== undefined ? <div className="mt-auto">{footer}</div> : null}
      </Card>
    );
  },
);
StatCard.displayName = "StatCard";
