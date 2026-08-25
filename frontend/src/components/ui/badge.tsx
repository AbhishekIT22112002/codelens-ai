/* eslint-disable react-refresh/only-export-components -- the cva variant map is exported alongside the component by design, so other surfaces can reuse the exact styles. */
import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";

import { cn } from "@/lib/utils";

/**
 * Badge styles.
 *
 * `success` / `warning` / `info` reuse the project risk + severity ramps rather
 * than inventing new colours, so a badge always reads the same as the score it
 * sits next to. For risk levels and finding severities prefer composing with
 * `riskBadgeClass()` / `severityTone()` from `@/lib/risk`:
 * `cn(badgeVariants({ variant: "outline" }), riskBadgeClass(level))`.
 */
export const badgeVariants = cva(
  [
    "inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-md border",
    "px-1.5 py-0.5 text-xs font-medium leading-none transition-colors",
    "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background",
    "[&_svg]:pointer-events-none [&_svg]:size-3 [&_svg]:shrink-0",
  ],
  {
    variants: {
      variant: {
        default: "border-transparent bg-primary text-primary-foreground",
        secondary: "border-transparent bg-secondary text-secondary-foreground",
        outline: "border-border bg-transparent text-foreground",
        destructive: "border-destructive/30 bg-destructive/10 text-destructive",
        success: "border-risk-low/30 bg-risk-low/10 text-risk-low",
        warning: "border-risk-medium/30 bg-risk-medium/10 text-risk-medium",
        info: "border-severity-info/30 bg-severity-info/10 text-severity-info",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  },
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>, VariantProps<typeof badgeVariants> {}

/**
 * Compact status chip. Renders a `<span>` so it can sit inline in table cells
 * and sentences without breaking the flow.
 */
export const Badge = React.forwardRef<HTMLSpanElement, BadgeProps>(
  ({ className, variant, ...props }, ref) => (
    <span ref={ref} className={cn(badgeVariants({ variant }), className)} {...props} />
  ),
);
Badge.displayName = "Badge";
