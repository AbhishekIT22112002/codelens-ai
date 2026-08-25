import * as React from "react";
import * as ProgressPrimitive from "@radix-ui/react-progress";

import { cn } from "@/lib/utils";

export interface ProgressProps extends React.ComponentPropsWithoutRef<
  typeof ProgressPrimitive.Root
> {
  /**
   * Raw CSS colour for the filled portion, e.g. `riskColor("high")` from
   * `@/lib/risk` — lets a bar carry the same tint as the score beside it.
   * Ignored when `indicatorClassName` already sets a background utility.
   */
  color?: string;
  /** Extra classes for the filled portion (Tailwind tints, rounded corners). */
  indicatorClassName?: string;
}

/**
 * Determinate progress bar.
 *
 * `value` is clamped into `0..max`; pass `null` (or omit it) for the
 * indeterminate state used while a job is queued and has no percentage yet.
 * Always supply an `aria-label` or `aria-labelledby` — Radix renders the
 * `progressbar` role but cannot name it for you.
 */
export const Progress = React.forwardRef<
  React.ElementRef<typeof ProgressPrimitive.Root>,
  ProgressProps
>(({ className, value, max = 100, color, indicatorClassName, ...props }, ref) => {
  const safeMax = Number.isFinite(max) && max > 0 ? max : 100;
  const numeric = typeof value === "number" && Number.isFinite(value) ? value : null;
  const clamped = numeric === null ? null : Math.min(safeMax, Math.max(0, numeric));
  const percent = clamped === null ? 0 : (clamped / safeMax) * 100;

  return (
    <ProgressPrimitive.Root
      ref={ref}
      value={clamped}
      max={safeMax}
      className={cn("relative h-2 w-full overflow-hidden rounded-full bg-muted", className)}
      {...props}
    >
      {clamped === null ? (
        <ProgressPrimitive.Indicator
          className={cn("shimmer h-full w-full rounded-full bg-primary/40", indicatorClassName)}
        />
      ) : (
        <ProgressPrimitive.Indicator
          className={cn(
            "h-full w-full rounded-full bg-primary transition-transform duration-500 ease-out-expo",
            indicatorClassName,
          )}
          style={{
            transform: `translateX(-${100 - percent}%)`,
            ...(color === undefined ? {} : { backgroundColor: color }),
          }}
        />
      )}
    </ProgressPrimitive.Root>
  );
});
Progress.displayName = "Progress";
