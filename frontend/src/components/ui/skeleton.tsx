import * as React from "react";

import { cn } from "@/lib/utils";

/**
 * A single shimmering placeholder block.
 *
 * `.shimmer` is the shared utility declared in `index.css` (it respects
 * `prefers-reduced-motion` through the global media query). Skeletons are
 * `aria-hidden` because the *container* is what should announce loading —
 * {@link SkeletonText} and {@link SkeletonCard} do that for you.
 *
 * @example
 * <Skeleton className="h-8 w-32" />
 */
export const Skeleton = React.forwardRef<HTMLDivElement, React.HTMLAttributes<HTMLDivElement>>(
  ({ className, ...props }, ref) => (
    <div
      ref={ref}
      aria-hidden="true"
      className={cn("shimmer rounded-md bg-muted", className)}
      {...props}
    />
  ),
);
Skeleton.displayName = "Skeleton";

export interface SkeletonTextProps extends React.HTMLAttributes<HTMLDivElement> {
  /** Number of lines to render (clamped to at least 1). Default `3`. */
  lines?: number;
  /** Classes applied to every line — use it to change the line height. */
  lineClassName?: string;
  /** Accessible label announced while the content loads. */
  label?: string;
}

/**
 * A paragraph-shaped placeholder: `lines` bars, the last one short so the block
 * reads like prose rather than a table.
 */
export const SkeletonText = React.forwardRef<HTMLDivElement, SkeletonTextProps>(
  ({ className, lines = 3, lineClassName, label = "Loading", ...props }, ref) => {
    const count = Math.max(1, Math.floor(lines));
    return (
      <div
        ref={ref}
        role="status"
        aria-live="polite"
        aria-label={label}
        className={cn("flex w-full flex-col gap-2", className)}
        {...props}
      >
        {Array.from({ length: count }, (_unused, index) => (
          <Skeleton
            key={index}
            className={cn("h-3.5", index === count - 1 ? "w-2/3" : "w-full", lineClassName)}
          />
        ))}
      </div>
    );
  },
);
SkeletonText.displayName = "SkeletonText";

export interface SkeletonCardProps extends React.HTMLAttributes<HTMLDivElement> {
  /** Body lines below the header. Default `3`. */
  lines?: number;
  /** Render a circular media placeholder (avatar / icon) in the header. */
  media?: boolean;
  /** Accessible label announced while the content loads. */
  label?: string;
}

/**
 * A card-shaped placeholder matching {@link Card}'s geometry — drop it straight
 * into a grid while the real cards are still in flight.
 */
export const SkeletonCard = React.forwardRef<HTMLDivElement, SkeletonCardProps>(
  ({ className, lines = 3, media = false, label = "Loading", ...props }, ref) => {
    const count = Math.max(0, Math.floor(lines));
    return (
      <div
        ref={ref}
        role="status"
        aria-live="polite"
        aria-label={label}
        className={cn("rounded-lg border border-border bg-card p-4 shadow-sm", className)}
        {...props}
      >
        <div className="flex items-center gap-3">
          {media ? <Skeleton className="size-8 shrink-0 rounded-full" /> : null}
          <div className="flex w-full flex-col gap-2">
            <Skeleton className="h-4 w-1/3" />
            <Skeleton className="h-3 w-1/2" />
          </div>
        </div>
        {count > 0 ? (
          <div className="mt-4 flex flex-col gap-2">
            {Array.from({ length: count }, (_unused, index) => (
              <Skeleton
                key={index}
                className={cn("h-3.5", index === count - 1 ? "w-2/3" : "w-full")}
              />
            ))}
          </div>
        ) : null}
      </div>
    );
  },
);
SkeletonCard.displayName = "SkeletonCard";
