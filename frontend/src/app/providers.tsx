/**
 * Every app-wide context, in the order the nesting has to happen.
 *
 * ```
 * ErrorBoundary          a render crash must not take the page with it, so it is outermost
 *   QueryClientProvider  server state, shared cache; see app/query-client.ts for the policy
 *     TooltipProvider    one provider means neighbouring tooltips share an open delay
 *       children         the router
 *       Toaster          mounted once, inside the tree so it inherits the theme
 * ```
 *
 * `ErrorBoundary` sits above the query client on purpose: its fallback card must be able to
 * render even when the failure came from the provider tree itself. The consequence is that
 * the fallback has no query cache and no toasts — which is why that card is written to be
 * entirely self-contained.
 *
 * `delayDuration` is 200 ms rather than Radix's 700 ms. This is a dense surface full of
 * icon-only controls where the tooltip is often the only label; waiting most of a second
 * for it feels broken. `skipDelayDuration` then lets a hand moving along a toolbar read the
 * next hint instantly.
 */

import { QueryClientProvider } from "@tanstack/react-query";
import * as React from "react";

import { queryClient } from "@/app/query-client";
import { ErrorBoundary } from "@/components/common/ErrorBoundary";
import { Toaster } from "@/components/ui/toast";
import { TooltipProvider } from "@/components/ui/tooltip";

export interface ProvidersProps {
  children: React.ReactNode;
}

export function Providers({ children }: ProvidersProps): React.JSX.Element {
  return (
    <ErrorBoundary>
      <QueryClientProvider client={queryClient}>
        <TooltipProvider delayDuration={200} skipDelayDuration={300}>
          {children}
          <Toaster />
        </TooltipProvider>
      </QueryClientProvider>
    </ErrorBoundary>
  );
}

export default Providers;
