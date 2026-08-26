import * as React from "react";
import {
  AlertTriangle,
  Lock,
  RefreshCw,
  SearchX,
  ServerCrash,
  WifiOff,
  type LucideIcon,
} from "lucide-react";

import { ApiRequestError } from "@/api/client";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/**
 * The failure state, with the server's own words in it.
 *
 * Every rejection from `@/api` is already an `ApiRequestError` whose `message` is the API's
 * `error.message` — written to be read by a human — so it is shown verbatim rather than
 * replaced with something vaguer. `requestId` is surfaced too: it is the one string that
 * makes a support conversation short.
 *
 * The icon and headline are chosen from the status, because "Not found", "No access" and
 * "Cannot reach the API" call for different reactions from the reader.
 *
 * A 404 is often *not* an error — a repository that has never been indexed, a PR with no
 * analysis yet. Prefer {@link import("./EmptyState").EmptyState} for those; the hooks that
 * expect them (`useLatestAnalysis`, `usePullRequestRisk`) already silence their toasts.
 *
 * @example
 * if (query.isError) {
 *   return <ErrorState error={query.error} onRetry={() => void query.refetch()} />;
 * }
 */
export interface ErrorStateProps extends Omit<React.HTMLAttributes<HTMLDivElement>, "children"> {
  /** Whatever was thrown. Normalised with `ApiRequestError.from`, so `unknown` is fine. */
  error?: unknown;
  /** Override the headline chosen from the status. */
  title?: string;
  /** Override the message from the error. */
  description?: React.ReactNode;
  /** Show a retry button wired to this. */
  onRetry?: () => void;
  /** Retry button text. Default `"Try again"`. */
  retryLabel?: string;
  /** An additional action beside retry, e.g. "Back to repositories". */
  action?: React.ReactNode;
  /** `sm` for inside a card; `md` for a whole panel. Default `md`. */
  size?: "sm" | "md";
  /** Draw a container. Default `true`. */
  bordered?: boolean;
  /** Override the icon chosen from the status. */
  icon?: LucideIcon;
}

/** Headline and icon per failure shape. */
function describe(error: ApiRequestError): { title: string; icon: LucideIcon } {
  if (error.isCanceled) {
    return { title: "Request cancelled", icon: AlertTriangle };
  }
  if (error.isNetworkError) {
    return { title: "Cannot reach the API", icon: WifiOff };
  }
  if (error.isNotFound) {
    return { title: "Not found", icon: SearchX };
  }
  if (error.isForbidden || error.isUnauthorized) {
    return { title: "You do not have access", icon: Lock };
  }
  if (error.isServerError) {
    return { title: "The server failed", icon: ServerCrash };
  }
  return { title: "Something went wrong", icon: AlertTriangle };
}

export const ErrorState = React.forwardRef<HTMLDivElement, ErrorStateProps>(
  (
    {
      error,
      title,
      description,
      onRetry,
      retryLabel = "Try again",
      action,
      size = "md",
      bordered = true,
      icon,
      className,
      ...props
    },
    ref,
  ) => {
    const apiError = ApiRequestError.from(error);
    const described = describe(apiError);
    const Icon = icon ?? described.icon;
    const headline = title ?? described.title;
    // `error` may legitimately be undefined when a caller supplies its own copy.
    const body = description ?? (error === undefined ? undefined : apiError.message);

    return (
      <div
        ref={ref}
        role="alert"
        className={cn(
          "flex flex-col items-center justify-center gap-2 text-center",
          size === "sm" ? "px-4 py-6" : "px-6 py-12",
          bordered && "rounded-lg border border-destructive/25 bg-destructive/5",
          className,
        )}
        {...props}
      >
        <span
          aria-hidden="true"
          className={cn(
            "flex items-center justify-center rounded-full bg-destructive/10 text-destructive",
            size === "sm" ? "size-8" : "size-10",
          )}
        >
          <Icon className={size === "sm" ? "size-4" : "size-5"} />
        </span>

        <h3 className={cn("font-medium text-foreground", size === "sm" ? "text-sm" : "text-base")}>
          {headline}
        </h3>

        {body !== undefined ? (
          <p className="max-w-md text-balance text-sm leading-relaxed text-muted-foreground">
            {body}
          </p>
        ) : null}

        {apiError.requestId !== null ? (
          <p className="font-mono text-[11px] text-muted-foreground/70">
            <span className="sr-only">Request id: </span>
            {apiError.requestId}
          </p>
        ) : null}

        {onRetry !== undefined || action !== undefined ? (
          <div className="mt-2 flex flex-wrap items-center justify-center gap-2">
            {onRetry !== undefined ? (
              <Button variant="outline" size="sm" onClick={onRetry}>
                <RefreshCw aria-hidden="true" />
                {retryLabel}
              </Button>
            ) : null}
            {action}
          </div>
        ) : null}
      </div>
    );
  },
);
ErrorState.displayName = "ErrorState";
