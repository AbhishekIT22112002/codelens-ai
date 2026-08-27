/* eslint-disable react-refresh/only-export-components -- the route table is the point of this module, and `createBrowserRouter` is a call rather than a constant expression, so the rule cannot see that the guards and fallbacks beside it are route-local by design. */
/**
 * The route table (build contract, section 12).
 *
 * ```
 * /login                                     LoginPage            outside the shell
 * /                                          AppShell             RequireAuth layout route
 *   (index)                                    DashboardPage
 *   repositories                                RepositoriesPage
 *   repositories/:repoId                        RepositoryPage
 *   repositories/:repoId/pulls                  PullRequestsPage
 *   repositories/:repoId/pulls/:prId            PullRequestPage
 *   repositories/:repoId/architecture           ArchitecturePage     lazy
 *   repositories/:repoId/code                   CodeExplorerPage     lazy
 *   repositories/:repoId/impact                 ImpactPage
 *   repositories/:repoId/assistant              AssistantPage        lazy
 *   settings                                    SettingsPage
 *   *                                           NotFoundPage
 * ```
 *
 * ## Why the 404 lives inside the shell
 *
 * There is exactly one catch-all, and it is a child of the authenticated layout. An unknown
 * URL from a signed-out visitor therefore hits `RequireAuth` first and is sent to `/login`
 * with the path remembered — a mistyped link does not advertise the shape of the app. A
 * signed-in user keeps the sidebar and the palette, which is what makes a 404 recoverable.
 *
 * ## Why three routes are lazy
 *
 * `ArchitecturePage` pulls in `@xyflow/react`, `CodeExplorerPage` pulls in Monaco, and
 * `AssistantPage` pulls in the Markdown renderer plus Monaco for its code citations.
 * Together those are by far the heaviest dependencies in the bundle, and none of them is
 * needed to answer the question this dashboard is usually opened for — "what is risky about
 * this pull request?". `React.lazy` puts each behind its own chunk (`vite.config.ts` already
 * splits `vendor-monaco` and `vendor-graph`), so the dashboard, the repository list and the
 * PR views load without paying for an editor and a graph renderer nobody asked for yet.
 * Everything else is eagerly imported: those routes are small, and a spinner between two
 * cheap pages is worse than the bytes.
 */

import * as React from "react";
import {
  createBrowserRouter,
  isRouteErrorResponse,
  Navigate,
  useLocation,
  useRouteError,
} from "react-router-dom";

import { ErrorBoundary } from "@/components/common/ErrorBoundary";
import { AppShell } from "@/components/layout/AppShell";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useIsAuthenticated } from "@/stores/authStore";
import DashboardPage from "@/pages/DashboardPage";
import ImpactPage from "@/pages/ImpactPage";
import LoginPage from "@/pages/LoginPage";
import NotFoundPage from "@/pages/NotFoundPage";
import PullRequestPage from "@/pages/PullRequestPage";
import PullRequestsPage from "@/pages/PullRequestsPage";
import RepositoriesPage from "@/pages/RepositoriesPage";
import RepositoryPage from "@/pages/RepositoryPage";
import { RepositorySettingsPage } from "@/pages/RepositorySettingsPage";
import SettingsPage from "@/pages/SettingsPage";

/* -------------------------------------------------------------------------- */
/* Heavy routes                                                               */
/* -------------------------------------------------------------------------- */

const ArchitecturePage = React.lazy(() => import("@/pages/ArchitecturePage"));
const CodeExplorerPage = React.lazy(() => import("@/pages/CodeExplorerPage"));
const AssistantPage = React.lazy(() => import("@/pages/AssistantPage"));

/** Where an unauthenticated visitor is sent, and where sign-out lands. */
export const LOGIN_PATH = "/login";

/** Where a successful sign-in goes when there is no remembered destination. */
export const DEFAULT_AUTHENTICATED_PATH = "/";

/* -------------------------------------------------------------------------- */
/* Guards and shared route chrome                                             */
/* -------------------------------------------------------------------------- */

/**
 * Gate for everything under the shell.
 *
 * The persisted token is hydrated synchronously by `zustand/persist`, so this decision is
 * already correct on the first render — a reload of a live session never flashes the login
 * page. Whether the token is *still valid* is a separate question, answered by the
 * `/auth/me` probe in `AppShell`; a dead token comes back as a 401 and the response
 * interceptor takes over from there.
 *
 * The attempted path travels in `location.state.from` as a plain string. The other half of
 * that contract is `readRedirectTarget` in `pages/LoginPage.tsx` — it lives there rather
 * than here so nothing has to import this module back and close a cycle.
 */
function RequireAuth({ children }: { children: React.ReactNode }): React.JSX.Element {
  const isAuthenticated = useIsAuthenticated();
  const location = useLocation();

  if (!isAuthenticated) {
    const from = `${location.pathname}${location.search}${location.hash}`;
    return <Navigate to={LOGIN_PATH} replace state={{ from }} />;
  }
  return <>{children}</>;
}

/**
 * Placeholder shown while a lazy route's chunk is in flight.
 *
 * Skeletons rather than a spinner: the shell is already on screen, so the honest signal is
 * "content is arriving here", not "something is happening somewhere".
 */
function RouteFallback(): React.JSX.Element {
  return (
    <div className="space-y-6 p-6" aria-busy="true" aria-live="polite">
      <span className="sr-only">Loading view…</span>
      <div className="space-y-2">
        <Skeleton className="h-6 w-56" />
        <Skeleton className="h-4 w-80" />
      </div>
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        {[0, 1, 2, 3].map((index) => (
          <Skeleton key={index} className="h-24 rounded-lg" />
        ))}
      </div>
      <Skeleton className="h-[26rem] rounded-lg" />
    </div>
  );
}

/**
 * Wrap a lazy element in its own `Suspense` and its own `ErrorBoundary`.
 *
 * Per-route rather than one boundary around the `Outlet`, so a chunk that fails to download
 * — a stale `index.html` after a deploy is the usual cause — offers "Try again" for that
 * view alone and leaves the rest of the shell alive.
 */
function LazyRoute({ children }: { children: React.ReactNode }): React.JSX.Element {
  return (
    <ErrorBoundary
      title="This view could not be loaded"
      description="Its code failed to download. That is usually a stale tab after a deploy — reloading the page fetches the current build."
    >
      <React.Suspense fallback={<RouteFallback />}>{children}</React.Suspense>
    </ErrorBoundary>
  );
}

/**
 * `errorElement` for the shell branch: anything the router itself throws (a bad param, a
 * loader rejection, a render error the page did not catch).
 *
 * Deliberately standalone — it renders without the shell, because the shell is what just
 * failed.
 */
function RouteErrorElement(): React.JSX.Element {
  const error = useRouteError();

  let heading = "Something went wrong";
  let detail = "The view could not be rendered.";

  if (isRouteErrorResponse(error)) {
    heading = `${String(error.status)} ${error.statusText}`;
    detail = typeof error.data === "string" && error.data !== "" ? error.data : detail;
  } else if (error instanceof Error) {
    detail = error.message;
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-background p-6">
      <div
        className="w-full max-w-lg space-y-4 rounded-lg border border-border bg-card p-6 shadow-panel"
        role="alert"
      >
        <div className="space-y-1">
          <h1 className="text-lg font-semibold tracking-tight text-card-foreground">{heading}</h1>
          <p className="text-sm text-muted-foreground">{detail}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button asChild>
            <a href={DEFAULT_AUTHENTICATED_PATH}>Back to the dashboard</a>
          </Button>
          <Button
            variant="outline"
            onClick={() => {
              window.location.reload();
            }}
          >
            Reload the page
          </Button>
        </div>
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Router                                                                     */
/* -------------------------------------------------------------------------- */

export const router = createBrowserRouter([
  {
    path: LOGIN_PATH,
    element: <LoginPage />,
    errorElement: <RouteErrorElement />,
  },
  {
    path: "/",
    element: (
      <RequireAuth>
        <AppShell />
      </RequireAuth>
    ),
    errorElement: <RouteErrorElement />,
    children: [
      { index: true, element: <DashboardPage /> },
      { path: "repositories", element: <RepositoriesPage /> },
      { path: "repositories/:repoId", element: <RepositoryPage /> },
      { path: "repositories/:repoId/pulls", element: <PullRequestsPage /> },
      { path: "repositories/:repoId/pulls/:prId", element: <PullRequestPage /> },
      {
        path: "repositories/:repoId/architecture",
        element: (
          <LazyRoute>
            <ArchitecturePage />
          </LazyRoute>
        ),
      },
      {
        path: "repositories/:repoId/code",
        element: (
          <LazyRoute>
            <CodeExplorerPage />
          </LazyRoute>
        ),
      },
      { path: "repositories/:repoId/impact", element: <ImpactPage /> },
      { path: "repositories/:repoId/settings", element: <RepositorySettingsPage /> },
      {
        path: "repositories/:repoId/assistant",
        element: (
          <LazyRoute>
            <AssistantPage />
          </LazyRoute>
        ),
      },
      { path: "settings", element: <SettingsPage /> },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
]);

export default router;
