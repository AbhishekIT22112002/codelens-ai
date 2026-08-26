import * as React from "react";

import { EMPTY_VALUE, formatDateTime, formatRelativeTime, type DateInput } from "@/lib/format";
import { cn } from "@/lib/utils";

/**
 * A self-refreshing relative timestamp: `3 minutes ago`, with the exact time on hover.
 *
 * Renders a real `<time datetime="…">`, so the machine-readable instant is in the DOM even
 * though the text is relative. The absolute form goes in `title` rather than a Radix tooltip,
 * so this works anywhere — including outside the app shell, which is where `TooltipProvider`
 * lives.
 *
 * ## The tick
 *
 * "2 minutes ago" left alone for an hour is simply wrong, so a recent timestamp re-renders on
 * a timer. Anything older than a day stops ticking: `"3 days ago"` will not change within a
 * session, and a hundred idle intervals in a long table is a real cost for no gain.
 *
 * @example
 * <TimeAgo value={repository.last_indexed_at} />
 * <TimeAgo value={job.completed_at} prefix="finished " refreshMs={0} />
 */
export interface TimeAgoProps extends Omit<React.HTMLAttributes<HTMLTimeElement>, "children"> {
  /** ISO-8601 string, epoch ms or `Date`. `null`/`undefined` renders `emptyText`. */
  value: DateInput;
  /** How often to re-render while the value is recent, in ms. `0` never ticks. Default 30s. */
  refreshMs?: number;
  /** Text for a missing or unparseable value. Default `"—"`. */
  emptyText?: string;
  /** Rendered before the relative time, inside the same element. */
  prefix?: string;
  /** Show the absolute date and time on hover. Default `true`. */
  showTitle?: boolean;
}

/** Stop ticking once a timestamp is this old (ms) — a day. */
const TICK_HORIZON_MS = 24 * 60 * 60 * 1000;

const DEFAULT_REFRESH_MS = 30_000;

/**
 * Normalise to an ISO string for the `datetime` attribute.
 *
 * `lib/format` keeps its own parser private, so this is a deliberately minimal echo of it: an
 * ISO string, epoch milliseconds or a `Date`, and `undefined` for anything unparseable.
 */
function toIsoString(value: DateInput): string | undefined {
  if (value === null || value === undefined) {
    return undefined;
  }
  const date =
    value instanceof Date ? value : new Date(typeof value === "number" ? value : value.trim());
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export const TimeAgo = React.forwardRef<HTMLTimeElement, TimeAgoProps>(
  (
    {
      value,
      refreshMs = DEFAULT_REFRESH_MS,
      emptyText = EMPTY_VALUE,
      prefix,
      showTitle = true,
      className,
      ...props
    },
    ref,
  ) => {
    const iso = toIsoString(value);

    // A counter, not the formatted text: `formatRelativeTime` is cheap, and keeping the
    // formatting in the render body means it is always consistent with the current props.
    const [, setTick] = React.useState(0);

    React.useEffect(() => {
      if (iso === undefined || refreshMs <= 0) {
        return;
      }
      // Older than a day: the wording will not change while this page is open.
      if (Date.now() - new Date(iso).getTime() > TICK_HORIZON_MS) {
        return;
      }
      const interval = setInterval(() => {
        setTick((previous) => previous + 1);
      }, refreshMs);
      return () => {
        clearInterval(interval);
      };
    }, [iso, refreshMs]);

    if (iso === undefined) {
      // A `<time>` with no `datetime` would have to contain a valid date string, and "—" is
      // not one — so the placeholder is a plain span. It takes neither the ref nor the rest of
      // the props, both of which are typed for a `<time>` element.
      return <span className={cn("text-muted-foreground", className)}>{emptyText}</span>;
    }

    return (
      <time
        ref={ref}
        dateTime={iso}
        title={showTitle ? formatDateTime(value) : undefined}
        className={cn("whitespace-nowrap", className)}
        {...props}
      >
        {prefix}
        {formatRelativeTime(value)}
      </time>
    );
  },
);
TimeAgo.displayName = "TimeAgo";
