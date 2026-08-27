/* eslint-disable react-refresh/only-export-components -- the nav descriptors are exported alongside the component on purpose: RepositoryNav and CommandPalette render the same sections, and splitting the array out would give three files one shape to agree about. */
/**
 * The left rail: where you are, and where else you can go.
 *
 * Two tiers. The top three links are the app — dashboard, the repository list, settings.
 * Below them, and only when a repository is open, the six views of that repository. That
 * second tier is the one that matters: the reason someone leaves a GitHub pull request and
 * comes here is to look at the same change from another angle, and every angle is one click
 * away from every other.
 *
 * Collapsed, it becomes a 3.5rem icon rail. The labels move into tooltips and the
 * `aria-label` stays on every button either way, so the rail is no less usable with a
 * screen reader than the expanded form.
 *
 * The nav descriptors below are the single source of truth for repository navigation:
 * `RepositoryNav` renders the same six sections as a tab strip and `CommandPalette` offers
 * them as jump targets, both from this array.
 */

import {
  Code2,
  FolderGit2,
  Gauge,
  GitPullRequest,
  LayoutDashboard,
  Network,
  PanelLeftClose,
  PanelLeftOpen,
  Radar,
  Settings,
  Sparkles,
  type LucideIcon,
} from "lucide-react";
import * as React from "react";
import { NavLink } from "react-router-dom";

import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { APP_NAME } from "@/lib/constants";
import { cn } from "@/lib/utils";
import type { Repository, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Nav descriptors — shared with RepositoryNav and CommandPalette             */
/* -------------------------------------------------------------------------- */

/** A top-level destination. */
export interface PrimaryNavItem {
  /** Stable key, also used as the command-palette id. */
  key: string;
  label: string;
  /** Absolute path. */
  to: string;
  icon: LucideIcon;
  /** One line for the command palette and the collapsed-rail tooltip. */
  description: string;
  /** Match the path exactly, so a child route does not light this item up. */
  end: boolean;
}

/** One of the six views of an open repository. */
export interface RepositorySection {
  key: string;
  label: string;
  /** Path relative to `/repositories/:repoId`. Empty string is the overview. */
  segment: string;
  icon: LucideIcon;
  description: string;
}

export const PRIMARY_NAV: readonly PrimaryNavItem[] = [
  {
    key: "dashboard",
    label: "Dashboard",
    to: "/",
    icon: LayoutDashboard,
    description: "Risk across every repository you have connected",
    end: true,
  },
  {
    key: "repositories",
    label: "Repositories",
    to: "/repositories",
    icon: FolderGit2,
    // `end: true` so opening a repository highlights its section instead of two rows at once.
    description: "Connect, index and browse repositories",
    end: true,
  },
  {
    key: "settings",
    label: "Settings",
    to: "/settings",
    icon: Settings,
    description: "Profile, GitHub installations and risk weights",
    end: false,
  },
];

export const REPOSITORY_SECTIONS: readonly RepositorySection[] = [
  {
    key: "overview",
    label: "Overview",
    segment: "",
    icon: Gauge,
    description: "Health, hotspots and the latest index",
  },
  {
    key: "pulls",
    label: "Pull Requests",
    segment: "pulls",
    icon: GitPullRequest,
    description: "Open pull requests ranked by risk",
  },
  {
    key: "architecture",
    label: "Architecture",
    segment: "architecture",
    icon: Network,
    description: "The dependency graph and its cycles",
  },
  {
    key: "code",
    label: "Code",
    segment: "code",
    icon: Code2,
    description: "Browse files, symbols and references",
  },
  {
    key: "impact",
    label: "Impact",
    segment: "impact",
    icon: Radar,
    description: "Blast radius of changing a symbol",
  },
  {
    key: "assistant",
    label: "Assistant",
    segment: "assistant",
    icon: Sparkles,
    description: "Ask questions about this codebase",
  },
  {
    key: "repo-settings",
    label: "Settings",
    segment: "settings",
    icon: Settings,
    description: "Analysis toggle, risk profile and disconnect",
  },
];

/** Build the path to one section of a repository. */
export function repositorySectionPath(repositoryId: UUID, segment: string): string {
  return segment === ""
    ? `/repositories/${repositoryId}`
    : `/repositories/${repositoryId}/${segment}`;
}

/* -------------------------------------------------------------------------- */
/* Shared row styling                                                        */
/* -------------------------------------------------------------------------- */

function rowClasses(isActive: boolean, collapsed: boolean): string {
  return cn(
    "group relative flex items-center gap-2.5 rounded-md text-sm font-medium transition-colors",
    "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
    collapsed ? "h-9 w-9 justify-center" : "h-9 px-2.5",
    isActive
      ? "bg-accent text-accent-foreground"
      : "text-muted-foreground hover:bg-accent/60 hover:text-foreground",
  );
}

/** The 2px bar that marks the active row. Purely decorative; `aria-current` does the work. */
function ActiveMarker({ visible }: { visible: boolean }): React.JSX.Element | null {
  if (!visible) {
    return null;
  }
  return (
    <span
      aria-hidden="true"
      className="absolute inset-y-1.5 -left-2 w-0.5 rounded-full bg-primary"
    />
  );
}

/* -------------------------------------------------------------------------- */
/* Sidebar                                                                    */
/* -------------------------------------------------------------------------- */

export interface SidebarProps {
  /** Render as the icon rail. */
  collapsed: boolean;
  /** Flip {@link collapsed}. Hidden when the sidebar is inside the mobile sheet. */
  onToggleCollapse?: () => void;
  /** The repository in the URL, if any. Present before its details have loaded. */
  repositoryId?: UUID | undefined;
  /** The loaded repository, for the section header. */
  repository?: Repository | null | undefined;
  /** Whether {@link repository} is still in flight. */
  repositoryLoading?: boolean;
  /** Called after any navigation — the mobile sheet closes itself with it. */
  onNavigate?: () => void;
  className?: string;
}

export function Sidebar({
  collapsed,
  onToggleCollapse,
  repositoryId,
  repository,
  repositoryLoading = false,
  onNavigate,
  className,
}: SidebarProps): React.JSX.Element {
  const handleNavigate = React.useCallback(() => {
    onNavigate?.();
  }, [onNavigate]);

  const repositoryLabel = repository?.full_name ?? null;

  return (
    <nav
      aria-label="Main"
      className={cn(
        "flex h-full flex-col border-r border-border bg-card",
        collapsed ? "w-14" : "w-60",
        className,
      )}
    >
      {/* Brand ------------------------------------------------------------- */}
      <div
        className={cn(
          "flex h-14 shrink-0 items-center border-b border-border",
          collapsed ? "justify-center px-0" : "gap-2.5 px-3",
        )}
      >
        <NavLink
          to="/"
          onClick={handleNavigate}
          aria-label={`${APP_NAME} — dashboard`}
          className={cn(
            "flex items-center gap-2.5 rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            collapsed && "justify-center",
          )}
        >
          <span
            aria-hidden="true"
            className="flex size-7 shrink-0 items-center justify-center rounded-md bg-primary font-mono text-xs font-semibold text-primary-foreground"
          >
            CL
          </span>
          {collapsed ? null : (
            <span className="truncate text-sm font-semibold tracking-tight text-foreground">
              {APP_NAME}
            </span>
          )}
        </NavLink>
      </div>

      <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto overflow-x-hidden px-2 py-3">
        {/* Primary nav --------------------------------------------------- */}
        <ul className="flex flex-col gap-0.5">
          {PRIMARY_NAV.map((item) => {
            const Icon = item.icon;
            return (
              <li key={item.key}>
                <SimpleTooltip
                  label={collapsed ? item.label : undefined}
                  side="right"
                  sideOffset={10}
                >
                  <NavLink
                    to={item.to}
                    end={item.end}
                    onClick={handleNavigate}
                    aria-label={collapsed ? item.label : undefined}
                    title={collapsed ? undefined : item.description}
                    className={({ isActive }) => rowClasses(isActive, collapsed)}
                  >
                    {({ isActive }) => (
                      <>
                        <ActiveMarker visible={isActive && !collapsed} />
                        <Icon className="size-4 shrink-0" aria-hidden="true" />
                        {collapsed ? null : <span className="truncate">{item.label}</span>}
                      </>
                    )}
                  </NavLink>
                </SimpleTooltip>
              </li>
            );
          })}
        </ul>

        {/* Repository sub-nav -------------------------------------------- */}
        {repositoryId === undefined ? null : (
          <div className="flex flex-col gap-1.5">
            <div className="border-t border-border pt-3">
              {collapsed ? (
                <p className="px-1 pb-1 text-center text-[10px] font-medium uppercase tracking-wide text-muted-foreground">
                  Repo
                </p>
              ) : repositoryLoading && repositoryLabel === null ? (
                <Skeleton className="mx-1 h-4 w-32" />
              ) : (
                <p
                  className="truncate px-2.5 pb-1 text-xs font-medium text-muted-foreground"
                  title={repositoryLabel ?? repositoryId}
                >
                  {repositoryLabel ?? "Repository"}
                </p>
              )}
            </div>

            <ul className="flex flex-col gap-0.5">
              {REPOSITORY_SECTIONS.map((section) => {
                const Icon = section.icon;
                return (
                  <li key={section.key}>
                    <SimpleTooltip
                      label={collapsed ? section.label : undefined}
                      side="right"
                      sideOffset={10}
                    >
                      <NavLink
                        to={repositorySectionPath(repositoryId, section.segment)}
                        end={section.segment === ""}
                        onClick={handleNavigate}
                        aria-label={collapsed ? section.label : undefined}
                        title={collapsed ? undefined : section.description}
                        className={({ isActive }) => rowClasses(isActive, collapsed)}
                      >
                        {({ isActive }) => (
                          <>
                            <ActiveMarker visible={isActive && !collapsed} />
                            <Icon className="size-4 shrink-0" aria-hidden="true" />
                            {collapsed ? null : <span className="truncate">{section.label}</span>}
                          </>
                        )}
                      </NavLink>
                    </SimpleTooltip>
                  </li>
                );
              })}
            </ul>
          </div>
        )}
      </div>

      {/* Collapse toggle ------------------------------------------------- */}
      {onToggleCollapse === undefined ? null : (
        <div
          className={cn("shrink-0 border-t border-border p-2", collapsed && "flex justify-center")}
        >
          <SimpleTooltip
            label={collapsed ? "Expand sidebar" : undefined}
            side="right"
            sideOffset={10}
          >
            <button
              type="button"
              onClick={onToggleCollapse}
              aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
              aria-expanded={!collapsed}
              className={cn(
                "flex items-center gap-2.5 rounded-md text-sm font-medium text-muted-foreground transition-colors",
                "hover:bg-accent/60 hover:text-foreground",
                "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
                collapsed ? "size-9 justify-center" : "h-9 w-full px-2.5",
              )}
            >
              {collapsed ? (
                <PanelLeftOpen className="size-4" aria-hidden="true" />
              ) : (
                <>
                  <PanelLeftClose className="size-4" aria-hidden="true" />
                  <span>Collapse</span>
                </>
              )}
            </button>
          </SimpleTooltip>
        </div>
      )}
    </nav>
  );
}

export default Sidebar;
