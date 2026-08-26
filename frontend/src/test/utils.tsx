/**
 * Rendering helpers for component tests.
 *
 * Almost every component in this app needs three things in scope before it will render at
 * all: a TanStack Query client (any hook), a router (any `<Link>`, `useParams` or
 * `useNavigate`) and a Radix `TooltipProvider` (Radix throws outright without one). This
 * module wires all three so a test can say what it is actually about:
 *
 * ```ts
 * renderWithProviders(<FindingsList findings={[makeFinding()]} />);
 * renderWithProviders(<AssistantPage />, { route: "/repositories/abc/assistant" });
 * ```
 *
 * ## Why a fresh client per render
 *
 * A module-level client would leak cached data and in-flight retries between tests, which is
 * the classic source of a suite that passes alone and fails in sequence. {@link
 * createTestQueryClient} builds a new one each time with `retry: false` — a test asserting an
 * error state must not wait out a retry, and the app's real single retry would double every
 * failure path's runtime.
 *
 * ## Offline by construction
 *
 * Nothing here talks to a network. `queryFn`s are either mocked by the test or never enabled
 * (the hooks guard on an id), so the suite runs with no backend. A component that *does* fetch
 * should have its API module mocked with `vi.mock` — never a live `axios`.
 */

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  render,
  renderHook,
  type RenderHookOptions,
  type RenderHookResult,
  type RenderOptions,
  type RenderResult,
} from "@testing-library/react";
import * as React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

import { TooltipProvider } from "@/components/ui/tooltip";

/* ========================================================================== */
/* Query client                                                               */
/* ========================================================================== */

/**
 * A query client tuned for tests: no retries, no refetch-on-focus, no GC mid-test.
 *
 * `console.error` is left alone — React Query v5 has no logger to silence, and a query that
 * throws in a test *should* be loud.
 */
export function createTestQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false,
        // 0 keeps every test's first render a real "loading" state rather than a cache hit
        // inherited from a sibling assertion in the same file.
        staleTime: 0,
        gcTime: Number.POSITIVE_INFINITY,
        refetchOnWindowFocus: false,
        refetchOnReconnect: false,
        refetchOnMount: true,
      },
      mutations: {
        retry: false,
      },
    },
  });
}

/* ========================================================================== */
/* Providers                                                                  */
/* ========================================================================== */

/** Options shared by {@link renderWithProviders} and {@link renderHookWithProviders}. */
export interface ProviderOptions {
  /** Reuse a client the test already holds (to seed the cache, or assert on it). */
  queryClient?: QueryClient;
  /** Initial URL. Default `"/"`. */
  route?: string;
  /**
   * A route pattern to mount the tree under, e.g. `"/repositories/:repoId/assistant"`.
   *
   * Needed whenever the component under test reads `useParams`: `MemoryRouter` alone puts
   * nothing in the params bag. When omitted the children render directly under the router.
   */
  path?: string;
}

interface ProvidersProps extends ProviderOptions {
  children: React.ReactNode;
}

/**
 * The provider stack, in the same nesting order as `app/providers.tsx`.
 *
 * `ErrorBoundary` and `Toaster` are deliberately left out: a boundary would swallow the very
 * render error a test wants to see, and the toaster is a portal that clutters every
 * `screen.getByText`. Assert on toasts by spying on `@/components/ui/toast` instead.
 */
export function TestProviders({
  children,
  queryClient,
  route = "/",
  path,
}: ProvidersProps): React.JSX.Element {
  // One client for the life of this render, even across re-renders: a `useState` initialiser
  // rather than a bare call, which would build a new cache on every render pass.
  const [client] = React.useState(() => queryClient ?? createTestQueryClient());

  return (
    <QueryClientProvider client={client}>
      <TooltipProvider delayDuration={0} skipDelayDuration={0}>
        <MemoryRouter initialEntries={[route]}>
          {path === undefined ? (
            children
          ) : (
            <Routes>
              <Route path={path} element={children} />
            </Routes>
          )}
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>
  );
}

/* ========================================================================== */
/* render                                                                     */
/* ========================================================================== */

/** What {@link renderWithProviders} returns: RTL's result plus the client it used. */
export interface RenderWithProvidersResult extends RenderResult {
  /** The client the tree was rendered with — seed it, or assert on its cache. */
  queryClient: QueryClient;
}

/**
 * Render `ui` inside the provider stack.
 *
 * @param ui The element under test.
 * @param options {@link ProviderOptions} plus anything RTL's `render` accepts.
 *
 * @example
 * const { queryClient } = renderWithProviders(<ConversationList repositoryId={id} />);
 * queryClient.setQueryData(queryKeys.conversations(id), [makeConversation()]);
 */
export function renderWithProviders(
  ui: React.ReactElement,
  options: ProviderOptions & Omit<RenderOptions, "wrapper"> = {},
): RenderWithProvidersResult {
  const { queryClient, route, path, ...renderOptions } = options;
  const client = queryClient ?? createTestQueryClient();

  const result = render(ui, {
    ...renderOptions,
    wrapper: ({ children }) => (
      <TestProviders queryClient={client} route={route} path={path}>
        {children}
      </TestProviders>
    ),
  });

  return { ...result, queryClient: client };
}

/* ========================================================================== */
/* renderHook                                                                 */
/* ========================================================================== */

/** What {@link renderHookWithProviders} returns. */
export interface RenderHookWithProvidersResult<TResult, TProps>
  extends RenderHookResult<TResult, TProps> {
  queryClient: QueryClient;
}

/**
 * `renderHook` inside the same provider stack — for testing hooks such as `useJobPolling`.
 *
 * @param hook The hook body to run.
 * @param options {@link ProviderOptions} plus anything RTL's `renderHook` accepts.
 */
export function renderHookWithProviders<TResult, TProps>(
  hook: (initialProps: TProps) => TResult,
  options: ProviderOptions & Omit<RenderHookOptions<TProps>, "wrapper"> = {},
): RenderHookWithProvidersResult<TResult, TProps> {
  const { queryClient, route, path, ...hookOptions } = options;
  const client = queryClient ?? createTestQueryClient();

  const result = renderHook(hook, {
    ...hookOptions,
    wrapper: ({ children }) => (
      <TestProviders queryClient={client} route={route} path={path}>
        {children}
      </TestProviders>
    ),
  });

  return { ...result, queryClient: client };
}

/* ========================================================================== */
/* Misc                                                                       */
/* ========================================================================== */

/**
 * Flush pending promise callbacks without advancing any timer.
 *
 * Useful after a mocked `queryFn` resolves but before asserting on the rendered result, in a
 * test that also installs fake timers (where `waitFor`'s own polling cannot tick).
 */
export async function flushPromises(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
}

export { createTestQueryClient as createQueryClient };
