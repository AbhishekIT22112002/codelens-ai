/**
 * `/repositories/:repoId/settings` — the repository's own settings.
 *
 * ## Why this page exists
 *
 * `RepositorySettings` was already written, tested and complete — analysis toggle, risk
 * profile, and the delete with its type-the-full-name confirmation — but nothing ever
 * imported it. There was no route and no nav entry, so the only destructive action in
 * the product was unreachable and users concluded there was no way to remove a
 * repository at all.
 *
 * This page is deliberately thin: it resolves the id from the URL, handles the three
 * states a fetch can be in, and hands the repository to the component that does the
 * real work. Everything else stays where it already was.
 */

import * as React from "react";
import { useParams } from "react-router-dom";

import { ErrorState } from "@/components/common/ErrorState";
import { Skeleton } from "@/components/ui/skeleton";
import { RepositorySettings } from "@/features/repositories/RepositorySettings";
import { useRepository } from "@/hooks/useRepositories";
import type { UUID } from "@/types";

/**
 * Page padding lives here, not in AppShell.
 *
 * `<main>` wraps the router outlet with no padding at all, so every page supplies its
 * own -- RepositoriesPage uses `max-w-7xl p-4 sm:p-6`. Settings is a narrow column of
 * forms rather than a grid of cards, so it caps at `max-w-3xl`; full width would
 * stretch a short switch list across an entire desktop monitor.
 */
const PAGE = "mx-auto w-full max-w-3xl space-y-4 p-4 sm:p-6";

export function RepositorySettingsPage(): React.ReactElement {
  const { repoId } = useParams<{ repoId: string }>();
  const repositoryId = repoId as UUID | undefined;

  const query = useRepository(repositoryId);

  if (query.isLoading) {
    return (
      <div className={PAGE}>
        <Skeleton className="h-8 w-56" />
        <Skeleton className="h-40 w-full" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  if (query.isError || query.data == null) {
    return (
      <div className={PAGE}>
        <ErrorState
          title="Could not load the repository"
          error={query.error}
          onRetry={() => void query.refetch()}
        />
      </div>
    );
  }

  return (
    <div className={PAGE}>
      <RepositorySettings repository={query.data} />
    </div>
  );
}

export default RepositorySettingsPage;
