/**
 * The top bar: where am I, how do I search, whose session is this.
 *
 * Breadcrumbs are derived from the URL rather than passed down, so they cannot fall out of
 * step with the router. The two identifiers a path can contain — a repository id and a pull
 * request id — are resolved to human labels through the same query keys the pages
 * themselves use (`queryKeys.repositories.detail`, `queryKeys.pullRequests.detail`), so the
 * lookup is a cache read rather than a second request in every case except a deep link
 * opened cold.
 *
 * The search trigger is a real button showing its own shortcut. Discoverability is the
 * whole reason it exists: a palette nobody knows about is a palette nobody uses.
 */

import { HelpCircle, LogOut, Menu, Monitor, Moon, Search, Settings, Sun, type LucideIcon } from "lucide-react";
import * as React from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { auth as authApi, pullRequests as pullRequestsApi } from "@/api";
import { queryKeys } from "@/app/query-keys";
import { PALETTE_SHORTCUT_KEYS } from "@/components/layout/CommandPalette";
import { REPOSITORY_SECTIONS } from "@/components/layout/Sidebar";
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Kbd, KbdGroup } from "@/components/ui/kbd";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { useTheme } from "@/hooks/useTheme";
import { truncateMiddle } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useAuthStore, useCurrentUser } from "@/stores/authStore";
import { THEME_PREFERENCES, type ThemePreference } from "@/stores/uiStore";
import type { Repository, UUID } from "@/types";

/** One breadcrumb. The last one is the current page and carries no link. */
interface Crumb {
  key: string;
  label: string;
  to?: string;
  /** Render in the monospace face — ids, refs, PR numbers. */
  mono?: boolean;
}

const THEME_ICONS: Record<ThemePreference, LucideIcon> = {
  light: Sun,
  dark: Moon,
  system: Monitor,
};

const THEME_LABELS: Record<ThemePreference, string> = {
  light: "Light",
  dark: "Dark",
  system: "System",
};

/** Initials for the avatar fallback: from the name if there is one, else the email. */
function initialsFor(fullName: string | null | undefined, email: string | undefined): string {
  const source =
    fullName !== null && fullName !== undefined && fullName.trim() !== ""
      ? fullName.trim()
      : (email ?? "");
  const parts = source.split(/[\s._@-]+/).filter((part) => part !== "");
  const first = parts[0];
  const second = parts[1];
  if (first === undefined) {
    return "?";
  }
  const head = first.charAt(0);
  const tail = second === undefined ? first.charAt(1) : second.charAt(0);
  return `${head}${tail}`.toUpperCase() || "?";
}

export interface TopBarProps {
  /** Repository in the current URL, if any. */
  repositoryId?: UUID | undefined;
  /** Already-loaded repository, so the breadcrumb has a name on the first paint. */
  repository?: Repository | null | undefined;
  /** Pull request in the current URL, if any. */
  pullRequestId?: UUID | undefined;
  /** Open the sidebar sheet. Rendered on small screens only. */
  onOpenSidebar?: () => void;
  /** Open the command palette. */
  onOpenPalette: () => void;
  /** Open the per-page help panel (also Ctrl+H). */
  onOpenHelp?: () => void;
}

export function TopBar({
  repositoryId,
  repository,
  pullRequestId,
  onOpenSidebar,
  onOpenPalette,
  onOpenHelp,
}: TopBarProps): React.JSX.Element {
  const location = useLocation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const user = useCurrentUser();
  const logout = useAuthStore((state) => state.logout);
  const { theme, setTheme } = useTheme();

  // Resolve the PR number for the breadcrumb. Same key as `PullRequestPage`, so on a normal
  // click-through this resolves from cache and never touches the network.
  const pullRequestQuery = useQuery({
    queryKey: queryKeys.pullRequests.detail(pullRequestId ?? ""),
    queryFn: () => pullRequestsApi.detail(pullRequestId ?? ""),
    enabled: pullRequestId !== undefined,
    // A breadcrumb is not worth a toast; the page below shows the real failure.
    meta: { silenceError: true },
  });

  const signOut = useMutation({
    mutationFn: () => authApi.logout(),
    meta: { silenceError: true },
    // Advisory endpoint: the token is stateless, so the local reset is what actually signs
    // the user out. It has to happen whether or not the call succeeded.
    onSettled: () => {
      logout();
      queryClient.clear();
      void navigate("/login", { replace: true });
    },
  });

  const crumbs = React.useMemo<Crumb[]>(() => {
    const segments = location.pathname.split("/").filter((segment) => segment !== "");
    const first = segments[0];

    if (first === undefined) {
      return [{ key: "dashboard", label: "Dashboard" }];
    }

    if (first === "settings") {
      return [{ key: "settings", label: "Settings" }];
    }

    if (first !== "repositories") {
      return [{ key: "unknown", label: "Not found" }];
    }

    const list: Crumb[] = [
      {
        key: "repositories",
        label: "Repositories",
        to: repositoryId === undefined ? undefined : "/repositories",
      },
    ];

    if (repositoryId === undefined) {
      return list;
    }

    list.push({
      key: "repository",
      label: repository?.full_name ?? truncateMiddle(repositoryId, 16),
      to: `/repositories/${repositoryId}`,
      mono: repository?.full_name === undefined,
    });

    const sectionSegment = segments[2];
    if (sectionSegment === undefined) {
      return list;
    }

    const section = REPOSITORY_SECTIONS.find((entry) => entry.segment === sectionSegment);
    list.push({
      key: `section-${sectionSegment}`,
      label: section?.label ?? sectionSegment,
      to:
        pullRequestId === undefined ? undefined : `/repositories/${repositoryId}/${sectionSegment}`,
    });

    if (pullRequestId !== undefined) {
      const number = pullRequestQuery.data?.number;
      list.push({
        key: "pull-request",
        label: number === undefined ? truncateMiddle(pullRequestId, 12) : `#${String(number)}`,
        mono: true,
      });
    }

    return list;
  }, [
    location.pathname,
    pullRequestId,
    pullRequestQuery.data?.number,
    repository?.full_name,
    repositoryId,
  ]);

  const ThemeIcon = THEME_ICONS[theme];
  const email = user?.email;
  const fullName = user?.full_name ?? null;

  return (
    <header className="flex h-14 shrink-0 items-center gap-3 border-b border-border bg-card/60 px-3 backdrop-blur supports-[backdrop-filter]:bg-card/60 sm:px-4">
      {onOpenSidebar === undefined ? null : (
        <Button
          variant="ghost"
          size="icon"
          className="lg:hidden"
          aria-label="Open navigation"
          onClick={onOpenSidebar}
        >
          <Menu aria-hidden="true" />
        </Button>
      )}

      {/* Breadcrumbs ------------------------------------------------------- */}
      <nav aria-label="Breadcrumb" className="min-w-0 flex-1">
        <ol className="flex min-w-0 items-center gap-1.5 text-sm">
          {crumbs.map((crumb, index) => {
            const isLast = index === crumbs.length - 1;
            return (
              <li key={crumb.key} className="flex min-w-0 items-center gap-1.5">
                {index === 0 ? null : (
                  <span aria-hidden="true" className="select-none text-muted-foreground/50">
                    /
                  </span>
                )}
                {crumb.to !== undefined && !isLast ? (
                  <Link
                    to={crumb.to}
                    className={cn(
                      "truncate rounded text-muted-foreground transition-colors hover:text-foreground",
                      "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                      crumb.mono === true && "font-mono text-xs",
                    )}
                  >
                    {crumb.label}
                  </Link>
                ) : (
                  <span
                    aria-current={isLast ? "page" : undefined}
                    className={cn(
                      "truncate",
                      isLast ? "font-medium text-foreground" : "text-muted-foreground",
                      crumb.mono === true && "font-mono text-xs",
                    )}
                  >
                    {crumb.label}
                  </span>
                )}
              </li>
            );
          })}
        </ol>
      </nav>

      {/* Search trigger --------------------------------------------------- */}
      <button
        type="button"
        onClick={onOpenPalette}
        aria-label="Search repositories, pull requests and symbols"
        aria-keyshortcuts="Meta+K Control+K"
        className={cn(
          "group hidden h-8 items-center gap-2 rounded-md border border-border bg-background/60 pl-2.5 pr-2 text-sm",
          "text-muted-foreground transition-colors hover:border-input hover:text-foreground",
          "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
          "sm:flex sm:w-56 lg:w-72",
        )}
      >
        <Search className="size-4 shrink-0" aria-hidden="true" />
        <span className="flex-1 text-left">Search…</span>
        <KbdGroup aria-hidden="true">
          {PALETTE_SHORTCUT_KEYS.map((key) => (
            <Kbd key={key}>{key}</Kbd>
          ))}
        </KbdGroup>
      </button>

      <Button
        variant="ghost"
        size="icon"
        className="sm:hidden"
        aria-label="Search repositories, pull requests and symbols"
        onClick={onOpenPalette}
      >
        <Search aria-hidden="true" />
      </Button>

      {/* Help -------------------------------------------------------------- */}
      {onOpenHelp === undefined ? null : (
        <SimpleTooltip label="How to read this page (?)">
          <Button
            variant="ghost"
            size="icon"
            aria-label="How to read this page"
            onClick={onOpenHelp}
          >
            <HelpCircle aria-hidden="true" />
          </Button>
        </SimpleTooltip>
      )}

      {/* Theme ------------------------------------------------------------ */}
      <DropdownMenu>
        <SimpleTooltip label="Theme">
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="icon" aria-label={`Theme: ${THEME_LABELS[theme]}`}>
              <ThemeIcon aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
        </SimpleTooltip>
        <DropdownMenuContent align="end" className="w-40">
          <DropdownMenuLabel>Theme</DropdownMenuLabel>
          <DropdownMenuSeparator />
          <DropdownMenuRadioGroup
            value={theme}
            onValueChange={(value) => {
              setTheme(value as ThemePreference);
            }}
          >
            {THEME_PREFERENCES.map((preference) => {
              const Icon = THEME_ICONS[preference];
              return (
                <DropdownMenuRadioItem key={preference} value={preference}>
                  <Icon aria-hidden="true" />
                  {THEME_LABELS[preference]}
                </DropdownMenuRadioItem>
              );
            })}
          </DropdownMenuRadioGroup>
        </DropdownMenuContent>
      </DropdownMenu>

      {/* User menu -------------------------------------------------------- */}
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            aria-label={email === undefined ? "Account" : `Account: ${email}`}
            className={cn(
              "flex shrink-0 items-center gap-2 rounded-md p-0.5 transition-colors hover:bg-accent/60",
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
            )}
          >
            {user === null ? (
              <Skeleton className="size-8 rounded-full" />
            ) : (
              <Avatar>
                {user.avatar_url === null || user.avatar_url === undefined ? null : (
                  <AvatarImage src={user.avatar_url} alt="" />
                )}
                <AvatarFallback>{initialsFor(fullName, email)}</AvatarFallback>
              </Avatar>
            )}
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-60">
          <DropdownMenuLabel className="font-normal">
            <p className="truncate text-sm font-medium text-foreground">
              {fullName ?? user?.github_login ?? "Signed in"}
            </p>
            <p className="truncate text-xs text-muted-foreground">{email ?? "—"}</p>
          </DropdownMenuLabel>
          <DropdownMenuSeparator />
          <DropdownMenuItem asChild>
            <Link to="/settings">
              <Settings aria-hidden="true" />
              Settings
            </Link>
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          <DropdownMenuItem
            disabled={signOut.isPending}
            onSelect={(event) => {
              // Keep the menu from closing before the mutation is dispatched.
              event.preventDefault();
              signOut.mutate();
            }}
          >
            <LogOut aria-hidden="true" />
            {signOut.isPending ? "Signing out…" : "Sign out"}
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
    </header>
  );
}

export default TopBar;
