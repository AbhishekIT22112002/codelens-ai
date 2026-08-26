import * as React from "react";
import { Inbox, type LucideIcon } from "lucide-react";

import { cn } from "@/lib/utils";

/**
 * "There is nothing here — and here is what to do about it."
 *
 * Paired with {@link import("./ErrorState").ErrorState} and
 * {@link import("./LoadingState").LoadingState}, which share this geometry so a list swapping
 * between the three does not jump.
 *
 * An empty state is not a failure: a repository with no pull requests, a filter with no
 * matches and a never-indexed repository are all normal, and each deserves a different
 * `action`. Prefer a specific title ("No open pull requests") over a generic one.
 *
 * @example
 * <EmptyState
 *   icon={GitPullRequest}
 *   title="No open pull requests"
 *   description="Open a PR on GitHub and CodeLens will analyse it automatically."
 *   action={<Button onClick={openGithub}>View on GitHub</Button>}
 * />
 */
export interface EmptyStateProps extends Omit<React.HTMLAttributes<HTMLDivElement>, "children"> {
  /** Icon above the title. Default `Inbox`. */
  icon?: LucideIcon;
  /** One line. State what is absent, not that something went wrong. */
  title: string;
  /** One or two sentences: why it is empty, or what fills it. */
  description?: React.ReactNode;
  /** The primary way out — usually a `<Button>`. */
  action?: React.ReactNode;
  /** A quieter second option, e.g. "Clear filters". */
  secondaryAction?: React.ReactNode;
  /** `sm` for inside a card or a table body; `md` for a whole panel. Default `md`. */
  size?: "sm" | "md";
  /** Draw a dashed container. Default `true`. */
  bordered?: boolean;
}

export const EmptyState = React.forwardRef<HTMLDivElement, EmptyStateProps>(
  (
    {
      icon: Icon = Inbox,
      title,
      description,
      action,
      secondaryAction,
      size = "md",
      bordered = true,
      className,
      ...props
    },
    ref,
  ) => (
    <div
      ref={ref}
      className={cn(
        "flex flex-col items-center justify-center gap-2 text-center",
        size === "sm" ? "px-4 py-6" : "px-6 py-12",
        bordered && "rounded-lg border border-dashed border-border bg-card/40",
        className,
      )}
      {...props}
    >
      <span
        aria-hidden="true"
        className={cn(
          "flex items-center justify-center rounded-full bg-muted text-muted-foreground",
          size === "sm" ? "size-8" : "size-10",
        )}
      >
        <Icon className={size === "sm" ? "size-4" : "size-5"} />
      </span>

      <h3
        className={cn(
          "font-medium text-foreground",
          size === "sm" ? "text-sm" : "text-base",
        )}
      >
        {title}
      </h3>

      {description !== undefined ? (
        <p className="max-w-md text-balance text-sm leading-relaxed text-muted-foreground">
          {description}
        </p>
      ) : null}

      {action !== undefined || secondaryAction !== undefined ? (
        <div className="mt-2 flex flex-wrap items-center justify-center gap-2">
          {action}
          {secondaryAction}
        </div>
      ) : null}
    </div>
  ),
);
EmptyState.displayName = "EmptyState";
