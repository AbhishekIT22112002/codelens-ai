/**
 * The last line of defence: a render-phase crash becomes a card instead of a blank page.
 *
 * React only surfaces render errors to a **class** component — there is still no hook
 * equivalent of `componentDidCatch` — so this stays a class while everything around it is
 * a function component.
 *
 * ## What it catches, and what it does not
 *
 * It catches errors thrown while rendering, in lifecycle methods, and in constructors of
 * the tree below it. It does **not** catch errors in event handlers, in `setTimeout`, or in
 * rejected promises: those never pass through React's render phase. Failed requests are
 * therefore not this component's job — TanStack Query hands them to the view as `error`,
 * and `app/query-client.ts` raises the toast.
 *
 * ## Recovery
 *
 * "Try again" clears the captured error and re-renders the same subtree, which is a real
 * recovery when the cause was transient (a chunk that failed to load, a race against data
 * that has since arrived) and a no-op loop when it was not — so "Reload" is offered beside
 * it. `resetKeys` covers the common case automatically: pass the route path, and navigating
 * away from a broken view clears the error without the user pressing anything.
 *
 * The stack is rendered in development only. In production it is logged to the console and
 * nothing else: a stack trace on screen tells a user nothing they can act on, and tells
 * anyone else more about the build than they need.
 */

import { AlertTriangle, RefreshCw, RotateCcw } from "lucide-react";
import * as React from "react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { cn } from "@/lib/utils";

/** Arguments handed to a custom {@link ErrorBoundaryProps.fallback}. */
export interface ErrorFallbackProps {
  /** The thrown value, normalised to an `Error`. */
  error: Error;
  /** React's component stack, when it supplied one. */
  componentStack: string | null;
  /** Clear the error and re-render the subtree. */
  reset: () => void;
}

export interface ErrorBoundaryProps {
  children: React.ReactNode;
  /** Replace the default card entirely. */
  fallback?: (props: ErrorFallbackProps) => React.ReactNode;
  /** Heading of the default card. */
  title?: string;
  /** Body copy of the default card, replacing the generic apology. */
  description?: React.ReactNode;
  /**
   * Clear the error whenever one of these changes.
   *
   * Compared shallowly, element by element. Pass `[location.pathname]` to make navigation
   * itself the recovery.
   */
  resetKeys?: readonly unknown[];
  /** Side effect on capture — telemetry, a breadcrumb, a log line. */
  onError?: (error: Error, componentStack: string | null) => void;
  /** Side effect on recovery. */
  onReset?: () => void;
  /** Classes for the wrapper around the default card. */
  className?: string;
}

interface ErrorBoundaryState {
  error: Error | null;
  componentStack: string | null;
}

/** Anything can be thrown in JavaScript; only an `Error` has a usable message. */
function toError(thrown: unknown): Error {
  if (thrown instanceof Error) {
    return thrown;
  }
  if (typeof thrown === "string" && thrown !== "") {
    return new Error(thrown);
  }
  return new Error("An unexpected error occurred.");
}

function keysChanged(previous: readonly unknown[], next: readonly unknown[]): boolean {
  if (previous.length !== next.length) {
    return true;
  }
  return previous.some((value, index) => value !== next[index]);
}

export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { error: null, componentStack: null };
    this.reset = this.reset.bind(this);
    this.reload = this.reload.bind(this);
  }

  static getDerivedStateFromError(thrown: unknown): Partial<ErrorBoundaryState> {
    return { error: toError(thrown) };
  }

  override componentDidCatch(thrown: unknown, info: React.ErrorInfo): void {
    const error = toError(thrown);
    const componentStack = info.componentStack ?? null;
    this.setState({ componentStack });
    // Kept in production too: the console is the only place a support conversation can
    // start from once the stack is hidden from the page.
    console.error("[ErrorBoundary] uncaught render error", error, componentStack);
    this.props.onError?.(error, componentStack);
  }

  override componentDidUpdate(previous: ErrorBoundaryProps): void {
    if (this.state.error === null) {
      return;
    }
    const previousKeys = previous.resetKeys ?? [];
    const nextKeys = this.props.resetKeys ?? [];
    if (keysChanged(previousKeys, nextKeys)) {
      this.reset();
    }
  }

  reset(): void {
    this.setState({ error: null, componentStack: null });
    this.props.onReset?.();
  }

  reload(): void {
    if (typeof window !== "undefined") {
      window.location.reload();
    }
  }

  override render(): React.ReactNode {
    const { error, componentStack } = this.state;
    const { children, fallback, title, description, className } = this.props;

    if (error === null) {
      return children;
    }

    if (fallback !== undefined) {
      return fallback({ error, componentStack, reset: this.reset });
    }

    const showStack = import.meta.env.DEV;

    return (
      <div
        className={cn(
          "flex min-h-[60vh] w-full items-center justify-center bg-background p-6",
          className,
        )}
      >
        <Card className="w-full max-w-2xl" role="alert" aria-live="assertive">
          <CardHeader className="flex-row items-start gap-3 space-y-0">
            <span
              className="mt-0.5 flex size-9 shrink-0 items-center justify-center rounded-md bg-destructive/10 text-destructive"
              aria-hidden="true"
            >
              <AlertTriangle className="size-5" />
            </span>
            <div className="min-w-0 space-y-1">
              <CardTitle>{title ?? "This view failed to render"}</CardTitle>
              <CardDescription>
                {description ??
                  "The rest of the dashboard is still fine. Try again — if it keeps failing, reload the page, and the analysis is always readable on the pull request itself."}
              </CardDescription>
            </div>
          </CardHeader>

          <CardContent className="space-y-4">
            <p className="break-words rounded-md border border-border bg-muted/40 px-3 py-2 font-mono text-xs text-foreground">
              {error.message}
            </p>

            {showStack ? (
              <details className="group rounded-md border border-border bg-muted/20">
                <summary className="cursor-pointer select-none px-3 py-2 text-xs font-medium text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
                  Stack trace (development only)
                </summary>
                <div className="max-h-72 overflow-auto border-t border-border px-3 py-2">
                  <pre className="whitespace-pre-wrap break-words font-mono text-[11px] leading-relaxed text-muted-foreground">
                    {error.stack ?? error.message}
                    {componentStack === null ? null : `\n\nComponent stack:${componentStack}`}
                  </pre>
                </div>
              </details>
            ) : null}

            <div className="flex flex-wrap gap-2">
              <Button onClick={this.reset}>
                <RotateCcw aria-hidden="true" />
                Try again
              </Button>
              <Button variant="outline" onClick={this.reload}>
                <RefreshCw aria-hidden="true" />
                Reload the page
              </Button>
            </div>
          </CardContent>
        </Card>
      </div>
    );
  }
}

export default ErrorBoundary;
