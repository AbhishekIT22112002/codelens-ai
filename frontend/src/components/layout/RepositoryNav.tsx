/**
 * The repository context bar: which repository, how fresh, and its six views.
 *
 * It sits between the top bar and the page, and it exists because "which snapshot am I
 * reading?" is a question every one of those views raises. A graph, a blast radius and a
 * risk score are all statements about one indexed commit; showing the commit and its age
 * beside the tabs is what stops them being read as statements about `main` right now.
 *
 * The tab strip renders `REPOSITORY_SECTIONS` from `Sidebar` — the same array that drives
 * the sidebar sub-nav and the command palette, so a new section appears in all three at
 * once. The duplication with the sidebar is deliberate and follows GitHub's own repository
 * header: the rail is for moving between repositories, the strip is for moving inside one,
 * and it stays reachable when the rail is collapsed to icons.
 */

import { AlertTriangle, ExternalLink, GitBranch, Lock } from "lucide-react";
import * as React from "react";
import { NavLink } from "react-router-dom";

import { REPOSITORY_SECTIONS, repositorySectionPath } from "@/components/layout/Sidebar";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { formatDateTime, formatRelativeTime, formatSha } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { Repository, UUID } from "@/types";

export interface RepositoryNavProps {
  /** The repository in the URL. Always known, even before its details load. */
  repositoryId: UUID;
  /** The loaded repository. */
  repository?: Repository | null | undefined;
  /** Whether the repository request is in flight and nothing is cached yet. */
  isLoading?: boolean;
  /** Why the repository could not be loaded, if it could not. */
  error?: unknown;
}

/** A small label/value pair from the identity row. */
function Meta({
  icon,
  children,
  title,
}: {
  icon?: React.ReactNode;
  children: React.ReactNode;
  title?: string;
}): React.JSX.Element {
  return (
    <span className="flex items-center gap-1.5 text-xs text-muted-foreground" title={title}>
      {icon}
      {children}
    </span>
  );
}

export function RepositoryNav({
  repositoryId,
  repository,
  isLoading = false,
  error,
}: RepositoryNavProps): React.JSX.Element {
  const showSkeleton = isLoading && (repository === null || repository === undefined);
  const failureMessage =
    error === null || error === undefined
      ? null
      : error instanceof Error
        ? error.message
        : "This repository could not be loaded.";

  return (
    <div className="shrink-0 border-b border-border bg-card/40">
      {/* Identity ---------------------------------------------------------- */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 px-3 pb-2 pt-3 sm:px-4">
        {showSkeleton ? (
          <>
            <Skeleton className="h-5 w-52" />
            <Skeleton className="h-4 w-24" />
            <Skeleton className="h-4 w-32" />
          </>
        ) : repository === null || repository === undefined ? (
          <div className="flex min-w-0 items-center gap-2">
            {failureMessage === null ? (
              <span className="font-mono text-sm text-muted-foreground">{repositoryId}</span>
            ) : (
              <>
                <AlertTriangle className="size-4 shrink-0 text-destructive" aria-hidden="true" />
                <span className="truncate text-sm text-destructive" role="alert">
                  {failureMessage}
                </span>
              </>
            )}
          </div>
        ) : (
          <>
            <div className="flex min-w-0 items-baseline gap-1.5">
              <h1 className="min-w-0 truncate text-sm font-semibold tracking-tight text-foreground">
                <span className="text-muted-foreground">{repository.owner}</span>
                <span className="text-muted-foreground/60">/</span>
                <span>{repository.name}</span>
              </h1>
              {repository.is_private === true ? (
                <SimpleTooltip label="Private repository">
                  <span className="inline-flex shrink-0 text-muted-foreground">
                    <Lock className="size-3.5" aria-label="Private repository" />
                  </span>
                </SimpleTooltip>
              ) : null}
            </div>

            <Meta icon={<GitBranch className="size-3.5" aria-hidden="true" />}>
              <span className="font-mono">{repository.default_branch ?? "—"}</span>
            </Meta>

            {repository.last_indexed_sha === null || repository.last_indexed_sha === undefined ? (
              <Badge variant="outline" className="font-normal text-muted-foreground">
                Never indexed
              </Badge>
            ) : (
              <Meta title={formatDateTime(repository.last_indexed_at)}>
                Indexed{" "}
                <span className="font-mono text-foreground">
                  {formatSha(repository.last_indexed_sha)}
                </span>{" "}
                {formatRelativeTime(repository.last_indexed_at)}
              </Meta>
            )}

            {repository.analysis_enabled === false ? (
              <Badge variant="outline" className="font-normal text-risk-medium">
                Auto-analysis off
              </Badge>
            ) : null}

            <a
              href={repository.html_url}
              target="_blank"
              rel="noreferrer noopener"
              className={cn(
                "ml-auto flex shrink-0 items-center gap-1.5 rounded text-xs text-muted-foreground transition-colors",
                "hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              )}
            >
              Open on GitHub
              <ExternalLink className="size-3.5" aria-hidden="true" />
            </a>
          </>
        )}
      </div>

      {/* Tabs -------------------------------------------------------------- */}
      <nav aria-label="Repository sections" className="px-1 sm:px-2">
        <ul className="scrollbar-none flex items-center gap-1 overflow-x-auto">
          {REPOSITORY_SECTIONS.map((section) => {
            const Icon = section.icon;
            return (
              <li key={section.key} className="shrink-0">
                <NavLink
                  to={repositorySectionPath(repositoryId, section.segment)}
                  end={section.segment === ""}
                  className={({ isActive }) =>
                    cn(
                      "relative flex h-9 items-center gap-2 whitespace-nowrap rounded-t-md px-2.5 text-sm font-medium transition-colors",
                      "after:absolute after:inset-x-1 after:bottom-0 after:h-0.5 after:rounded-full after:content-['']",
                      "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
                      isActive
                        ? "text-foreground after:bg-primary"
                        : "text-muted-foreground after:bg-transparent hover:text-foreground",
                    )
                  }
                >
                  <Icon className="size-4 shrink-0" aria-hidden="true" />
                  {section.label}
                </NavLink>
              </li>
            );
          })}
        </ul>
      </nav>
    </div>
  );
}

export default RepositoryNav;
