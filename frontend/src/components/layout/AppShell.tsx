/**
 * The authenticated frame: rail on the left, bars on top, one scrolling pane for the page.
 *
 * ## Resolving "the active repository"
 *
 * The chrome needs the repository id from the URL, but `useParams` in a layout route only
 * sees the segments that route itself matched — `:repoId` belongs to a child. `useMatches`
 * returns the whole matched branch, so scanning it backwards finds the deepest `repoId` (and
 * `prId`) whatever the child route turns out to be. That id is then resolved to a repository
 * *once*, here, and passed to the sidebar, the top bar, the context bar and the palette;
 * because the request uses `queryKeys.repositories.detail`, the same key the pages use, it
 * costs nothing extra beyond the page's own fetch.
 *
 * ## The session probe
 *
 * A persisted token is hydrated synchronously, so the shell renders immediately — but the
 * token may have expired while the tab was closed. `GET /auth/me` is fired once per mount to
 * find out, and its answer refreshes the cached user (a changed avatar, name or role). A 401
 * is not handled here: the response interceptor in `api/client.ts` clears the session and
 * hard-navigates to `/login`, which is exactly right for a dead token.
 *
 * ## Scrolling
 *
 * The shell owns the viewport (`h-dvh`, `overflow-hidden`) and `<main>` is the only scroll
 * container. That keeps the bars and the rail fixed without `position: fixed`, and it means
 * a page can put its own sticky header inside `<main>` and have it behave.
 */

import { useQuery } from "@tanstack/react-query";
import * as React from "react";
import { Outlet, useMatches } from "react-router-dom";

import { HelpDialog, useHelpShortcut } from "@/components/layout/HelpDialog";

import { auth as authApi, repositories as repositoriesApi } from "@/api";
import { queryKeys } from "@/app/query-keys";
import { CommandPalette } from "@/components/layout/CommandPalette";
import { RepositoryNav } from "@/components/layout/RepositoryNav";
import { Sidebar } from "@/components/layout/Sidebar";
import { TopBar } from "@/components/layout/TopBar";
import { Sheet, SheetContent, SheetDescription, SheetTitle } from "@/components/ui/sheet";
import { useTheme } from "@/hooks/useTheme";
import { useAuthStore } from "@/stores/authStore";
import { useUiStore } from "@/stores/uiStore";
import type { UUID } from "@/types";

/** How long the `/auth/me` answer is trusted before another mount would re-ask. */
const SESSION_STALE_TIME_MS = 5 * 60_000;

/**
 * The deepest value of `param` in the matched route branch.
 *
 * Walks backwards so the most specific match wins, which matters for nested routes that
 * both carry the parameter.
 */
function useDeepestParam(param: string): UUID | undefined {
  const matches = useMatches();
  return React.useMemo(() => {
    for (let index = matches.length - 1; index >= 0; index -= 1) {
      const value = matches[index]?.params[param];
      if (typeof value === "string" && value !== "") {
        return value;
      }
    }
    return undefined;
  }, [matches, param]);
}

export function AppShell(): React.JSX.Element {
  // Applies `class="dark"` to <html> and keeps it in step with the OS when the preference
  // is "system". Mounted here so every authenticated route is themed.
  useTheme();

  const repositoryId = useDeepestParam("repoId");
  const pullRequestId = useDeepestParam("prId");

  const sidebarCollapsed = useUiStore((state) => state.sidebarCollapsed);
  const toggleSidebar = useUiStore((state) => state.toggleSidebar);
  const setCommandPaletteOpen = useUiStore((state) => state.setCommandPaletteOpen);
  const setLastRepositoryId = useUiStore((state) => state.setLastRepositoryId);
  const lastRepositoryId = useUiStore((state) => state.lastRepositoryId);
  const setUser = useAuthStore((state) => state.setUser);

  const [mobileNavOpen, setMobileNavOpen] = React.useState(false);

  /* ---- Session ------------------------------------------------------- */

  const sessionQuery = useQuery({
    queryKey: queryKeys.auth.me,
    queryFn: () => authApi.me(),
    staleTime: SESSION_STALE_TIME_MS,
    // A 401 is already being handled by the response interceptor, and any other failure
    // here would only produce a toast the user cannot act on.
    meta: { silenceError: true },
    retry: false,
  });

  React.useEffect(() => {
    if (sessionQuery.data !== undefined) {
      setUser(sessionQuery.data);
    }
  }, [sessionQuery.data, setUser]);

  /* ---- Active repository --------------------------------------------- */

  const repositoryQuery = useQuery({
    queryKey: queryKeys.repositories.detail(repositoryId ?? ""),
    queryFn: () => repositoriesApi.detail(repositoryId ?? ""),
    enabled: repositoryId !== undefined,
    // The page below renders the real error state; the chrome degrades to the raw id.
    meta: { silenceError: true },
  });

  const repository = repositoryQuery.data ?? null;

  React.useEffect(() => {
    if (repositoryId !== undefined && repositoryId !== lastRepositoryId) {
      setLastRepositoryId(repositoryId);
    }
  }, [lastRepositoryId, repositoryId, setLastRepositoryId]);

  /* ---- Handlers ------------------------------------------------------- */

  const [helpOpen, setHelpOpen] = React.useState(false);
  const toggleHelp = React.useCallback(() => {
    setHelpOpen((previous) => !previous);
  }, []);
  useHelpShortcut(toggleHelp);

  const openPalette = React.useCallback(() => {
    setCommandPaletteOpen(true);
  }, [setCommandPaletteOpen]);

  const openMobileNav = React.useCallback(() => {
    setMobileNavOpen(true);
  }, []);

  const closeMobileNav = React.useCallback(() => {
    setMobileNavOpen(false);
  }, []);

  return (
    <div className="flex h-dvh min-h-screen w-full overflow-hidden bg-background text-foreground">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:absolute focus:left-3 focus:top-3 focus:z-50 focus:rounded-md focus:bg-popover focus:px-3 focus:py-2 focus:text-sm focus:text-popover-foreground focus:shadow-panel"
      >
        Skip to content
      </a>

      {/* Desktop rail ------------------------------------------------------ */}
      <div className="hidden shrink-0 lg:block">
        <Sidebar
          collapsed={sidebarCollapsed}
          onToggleCollapse={toggleSidebar}
          repositoryId={repositoryId}
          repository={repository}
          repositoryLoading={repositoryQuery.isLoading}
        />
      </div>

      {/* Mobile rail ------------------------------------------------------- */}
      <Sheet open={mobileNavOpen} onOpenChange={setMobileNavOpen}>
        <SheetContent side="left" className="w-60 p-0" showCloseButton={false}>
          <SheetTitle className="sr-only">Navigation</SheetTitle>
          <SheetDescription className="sr-only">
            Move between the dashboard, your repositories and this repository&rsquo;s views.
          </SheetDescription>
          <Sidebar
            collapsed={false}
            repositoryId={repositoryId}
            repository={repository}
            repositoryLoading={repositoryQuery.isLoading}
            onNavigate={closeMobileNav}
            className="border-r-0"
          />
        </SheetContent>
      </Sheet>

      {/* Content column --------------------------------------------------- */}
      <div className="flex min-w-0 flex-1 flex-col">
        <TopBar
          repositoryId={repositoryId}
          repository={repository}
          pullRequestId={pullRequestId}
          onOpenSidebar={openMobileNav}
          onOpenPalette={openPalette}
          onOpenHelp={toggleHelp}
        />

        {repositoryId === undefined ? null : (
          <RepositoryNav
            repositoryId={repositoryId}
            repository={repository}
            isLoading={repositoryQuery.isLoading}
            error={repositoryQuery.error}
          />
        )}

        <main id="main-content" className="min-h-0 flex-1 overflow-y-auto">
          <Outlet />
        </main>

        <HelpDialog open={helpOpen} onOpenChange={setHelpOpen} />
      </div>

      <CommandPalette repositoryId={repositoryId} repository={repository} />
    </div>
  );
}

export default AppShell;
