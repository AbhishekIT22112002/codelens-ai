import * as React from "react";

import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/utils";

/**
 * Skeletons in the shape of the thing that is loading — never a spinner.
 *
 * A spinner says "wait"; a skeleton says "a table with five rows is arriving", which is why
 * the layout does not jump when it does. Pick the `variant` that matches what will replace it,
 * and keep `rows` close to the real count.
 *
 * The container announces itself once (`role="status"`); the individual `Skeleton` blocks are
 * already `aria-hidden`, so a reader hears "Loading" rather than a stream of empty boxes.
 *
 * @example
 * if (query.isLoading) return <LoadingState variant="table" rows={8} columns={5} />;
 * if (query.isLoading) return <LoadingState variant="cards" rows={6} label="Loading repositories" />;
 */
export interface LoadingStateProps extends Omit<React.HTMLAttributes<HTMLDivElement>, "children"> {
  /**
   * The shape to imitate.
   *
   * - `text` — a paragraph.
   * - `list` — rows of icon plus two lines (repositories, findings, symbols).
   * - `table` — a header bar and `rows` × `columns` cells.
   * - `cards` — a responsive grid of card placeholders.
   * - `stats` — a row of metric tiles.
   * - `panel` — one bordered card: header, body, footer.
   * - `page` — a page heading, a stat row and a panel.
   */
  variant?: "text" | "list" | "table" | "cards" | "stats" | "panel" | "page";
  /** How many rows / cards / tiles. Default `3` (`4` for `stats`). */
  rows?: number;
  /** Columns, for `table` only. Default `4`. */
  columns?: number;
  /** What a screen reader announces. Default `"Loading"`. */
  label?: string;
}

/** Deterministic pseudo-random widths, so rows look like content rather than a grid. */
const ROW_WIDTHS = ["w-[92%]", "w-[74%]", "w-[85%]", "w-[63%]", "w-[80%]", "w-[70%]"] as const;

function rowWidth(index: number): string {
  return ROW_WIDTHS[index % ROW_WIDTHS.length] ?? "w-3/4";
}

export const LoadingState = React.forwardRef<HTMLDivElement, LoadingStateProps>(
  ({ variant = "text", rows, columns = 4, label = "Loading", className, ...props }, ref) => {
    const count = Math.max(1, Math.floor(rows ?? (variant === "stats" ? 4 : 3)));
    const columnCount = Math.max(1, Math.floor(columns));

    const body = ((): React.ReactNode => {
      switch (variant) {
        case "text":
          // Bare `Skeleton` blocks rather than `SkeletonText`: that component declares its own
          // `role="status"`, and nesting two live regions makes a reader announce twice.
          return (
            <div className="flex w-full flex-col gap-2">
              {Array.from({ length: count }, (_unused, index) => (
                <Skeleton
                  key={index}
                  className={cn("h-3.5", index === count - 1 ? "w-2/3" : "w-full")}
                />
              ))}
            </div>
          );

        case "list":
          return (
            <div className="flex flex-col divide-y divide-border rounded-lg border border-border bg-card">
              {Array.from({ length: count }, (_unused, index) => (
                <div key={index} className="flex items-center gap-3 p-3">
                  <Skeleton className="size-8 shrink-0 rounded-md" />
                  <div className="flex min-w-0 flex-1 flex-col gap-2">
                    <Skeleton className={cn("h-3.5", rowWidth(index))} />
                    <Skeleton className="h-3 w-1/3" />
                  </div>
                  <Skeleton className="h-5 w-16 shrink-0 rounded-md" />
                </div>
              ))}
            </div>
          );

        case "table":
          return (
            <div className="overflow-hidden rounded-lg border border-border bg-card">
              <div className="flex items-center gap-4 border-b border-border bg-muted/40 px-3 py-2">
                {Array.from({ length: columnCount }, (_unused, index) => (
                  <Skeleton key={index} className={cn("h-3", index === 0 ? "w-32" : "w-16")} />
                ))}
              </div>
              <div className="divide-y divide-border">
                {Array.from({ length: count }, (_unused, rowIndex) => (
                  <div key={rowIndex} className="flex items-center gap-4 px-3 py-2.5">
                    {Array.from({ length: columnCount }, (_unused2, columnIndex) => (
                      <Skeleton
                        key={columnIndex}
                        className={cn(
                          "h-3.5",
                          columnIndex === 0
                            ? cn("max-w-[16rem] flex-1", rowWidth(rowIndex))
                            : "w-16",
                        )}
                      />
                    ))}
                  </div>
                ))}
              </div>
            </div>
          );

        case "cards":
          return (
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
              {Array.from({ length: count }, (_unused, index) => (
                <div key={index} className="rounded-lg border border-border bg-card p-4">
                  <div className="flex items-center gap-3">
                    <Skeleton className="size-8 shrink-0 rounded-md" />
                    <div className="flex w-full flex-col gap-2">
                      <Skeleton className="h-3.5 w-2/3" />
                      <Skeleton className="h-3 w-1/3" />
                    </div>
                  </div>
                  <div className="mt-4 flex flex-col gap-2">
                    <Skeleton className="h-3 w-full" />
                    <Skeleton className="h-3 w-3/5" />
                  </div>
                </div>
              ))}
            </div>
          );

        case "stats":
          return (
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {Array.from({ length: count }, (_unused, index) => (
                <div key={index} className="rounded-lg border border-border bg-card p-4">
                  <Skeleton className="h-3 w-24" />
                  <Skeleton className="mt-3 h-7 w-16" />
                  <Skeleton className="mt-2 h-3 w-20" />
                </div>
              ))}
            </div>
          );

        case "panel":
          return (
            <div className="rounded-lg border border-border bg-card">
              <div className="flex items-center justify-between gap-4 border-b border-border p-4">
                <Skeleton className="h-4 w-40" />
                <Skeleton className="h-7 w-24 rounded-md" />
              </div>
              <div className="flex flex-col gap-3 p-4">
                {Array.from({ length: count }, (_unused, index) => (
                  <Skeleton key={index} className={cn("h-3.5", rowWidth(index))} />
                ))}
              </div>
            </div>
          );

        case "page":
          return (
            <div className="flex flex-col gap-6">
              <div className="flex flex-col gap-2">
                <Skeleton className="h-6 w-64" />
                <Skeleton className="h-3.5 w-96 max-w-full" />
              </div>
              <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
                {Array.from({ length: 4 }, (_unused, index) => (
                  <div key={index} className="rounded-lg border border-border bg-card p-4">
                    <Skeleton className="h-3 w-24" />
                    <Skeleton className="mt-3 h-7 w-16" />
                  </div>
                ))}
              </div>
              <div className="rounded-lg border border-border bg-card">
                <div className="border-b border-border p-4">
                  <Skeleton className="h-4 w-40" />
                </div>
                <div className="flex flex-col gap-3 p-4">
                  {Array.from({ length: count }, (_unused, index) => (
                    <Skeleton key={index} className={cn("h-3.5", rowWidth(index))} />
                  ))}
                </div>
              </div>
            </div>
          );
      }
    })();

    return (
      <div
        ref={ref}
        role="status"
        aria-live="polite"
        aria-busy="true"
        aria-label={label}
        className={cn("w-full", className)}
        {...props}
      >
        {body}
      </div>
    );
  },
);
LoadingState.displayName = "LoadingState";
