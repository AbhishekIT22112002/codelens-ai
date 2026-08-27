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

export function RepositorySettingsPage(): React.ReactElement {
  const { repoId } = useParams<{ repoId: string }>();
  const repositoryId = repoId as UUID | undefined;

  const query = useRepository(repositoryId);

  if (query.isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-56" />
        <Skeleton className="h-40 w-full" />
        <Skeleton className="h-40 w-full" />
      </div>
    );
  }

  if (query.isError || query.data == null) {
    return (
      <ErrorState
        title="Could not load the repository"
        error={query.error}
        onRetry={() => void query.refetch()}
      />
    );
  }

  return <RepositorySettings repository={query.data} />;
}

export default RepositorySettingsPage;
