/**
 * Change impact analysis — the signature feature (spec sections 26–28).
 *
 * *"If I change `calculate_draft()`, what breaks?"* The API walks the dependency graph backwards
 * from one symbol and answers with the whole blast radius: direct callers, indirect callers, the
 * HTTP endpoints in the fallout, the tests that cover it, any cycle it sits in, and a
 * renderable sub-graph. This page is the question on the left and the answer on the right.
 *
 * ## The question lives in the URL
 *
 * `?symbol=&qn=&depth=&types=` — the codec is in `features/impact/ImpactForm.tsx`, which also
 * exports `impactAnalysisPath` for every "Analyze impact" button elsewhere in the app. Two
 * consequences worth stating:
 *
 * - A blast radius is a **link**. Pasting it into a pull-request thread is the point: the
 *   reviewer sees the same answer without repeating the search.
 * - `POST /repositories/{id}/impact-analysis` is a POST only because a relationship filter does
 *   not fit a query string; it is a pure read, so `useImpact` models it as a cached query keyed
 *   on the same parameters. Reloading the page costs nothing.
 *
 * ## Committing
 *
 * Choosing a **root** is a new question, so it waits for Analyze. Changing **depth** or the
 * **relationship filter** only refines a question that already has a root, so those commit
 * immediately and the previous answer stays on screen, dimmed, while the deeper one is computed
 * (`useImpact` keeps placeholder data for exactly this).
 */

import { Radar, Share2, Telescope } from "lucide-react";
import * as React from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";

import { codeExplorerPath } from "@/components/layout/CommandPalette";
import { CopyButton } from "@/components/common/CopyButton";
import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  EMPTY_IMPACT_VALUE,
  hasRoot,
  ImpactForm,
  impactSearchParams,
  readImpactValue,
  type ImpactFormValue,
} from "@/features/impact/ImpactForm";
import { ImpactResults } from "@/features/impact/ImpactResults";
import { useImpact, type ImpactRootRequest } from "@/hooks/useImpact";
import { formatNumber } from "@/lib/format";
import type { GraphNode, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Request                                                                    */
/* -------------------------------------------------------------------------- */

/**
 * Turn the committed question into an API body.
 *
 * `symbol_id` is exact and wins when present; `qualified_name` is the fallback a shared link
 * survives on. Only one is sent, so two spellings of the same question cannot produce two cache
 * entries.
 */
function toRequest(value: ImpactFormValue): ImpactRootRequest | undefined {
  if (!hasRoot(value)) {
    return undefined;
  }
  const bySymbolId = value.symbolId !== null && value.symbolId !== "";
  return {
    symbol_id: bySymbolId ? value.symbolId : null,
    qualified_name: bySymbolId ? null : value.qualifiedName,
    max_depth: value.maxDepth,
    relationship_types: value.relationshipTypes,
  };
}

/* -------------------------------------------------------------------------- */
/* Loading                                                                    */
/* -------------------------------------------------------------------------- */

/** The results column, before there is an answer in it. */
function ResultsSkeleton(): React.JSX.Element {
  return (
    <div className="space-y-4" aria-busy="true" aria-live="polite">
      <span className="sr-only">Computing the blast radius…</span>
      <div className="grid gap-4 lg:grid-cols-[minmax(0,20rem)_minmax(0,1fr)]">
        <Skeleton className="h-72 rounded-lg" />
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 xl:grid-cols-5">
            {[0, 1, 2, 3, 4].map((position) => (
              <Skeleton key={position} className="h-[4.5rem] rounded-lg" />
            ))}
          </div>
          <Skeleton className="h-80 rounded-lg" />
        </div>
      </div>
      <div className="grid gap-4 xl:grid-cols-2">
        {[0, 1, 2, 3].map((position) => (
          <Skeleton key={position} className="h-48 rounded-lg" />
        ))}
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

export default function ImpactPage(): React.JSX.Element {
  const { repoId } = useParams<{ repoId: string }>();
  const repositoryId: UUID | undefined = repoId;
  const [searchParams, setSearchParams] = useSearchParams();
  const navigate = useNavigate();

  const committed = React.useMemo(() => readImpactValue(searchParams), [searchParams]);
  const [draft, setDraft] = React.useState<ImpactFormValue>(committed);

  // The URL is the committed question; the draft follows it. `useSearchParams` returns a value
  // that is stable while `location.search` is, so this only runs on a real commit.
  React.useEffect(() => {
    setDraft(readImpactValue(searchParams));
  }, [searchParams]);

  const request = React.useMemo(() => toRequest(committed), [committed]);
  const query = useImpact(repositoryId, request);

  const isDirty =
    impactSearchParams(draft).toString() !== impactSearchParams(committed).toString();

  /* ---- Handlers -------------------------------------------------------- */

  const commit = React.useCallback(
    (value: ImpactFormValue) => {
      setSearchParams(impactSearchParams(value), { replace: true });
    },
    [setSearchParams],
  );

  const handleChange = React.useCallback(
    (value: ImpactFormValue, immediate: boolean) => {
      setDraft(value);
      if (immediate) {
        commit(value);
      }
    },
    [commit],
  );

  const handleSubmit = React.useCallback(() => {
    if (isDirty) {
      commit(draft);
      return;
    }
    void query.refetch();
  }, [commit, draft, isDirty, query]);

  const handleReset = React.useCallback(() => {
    setDraft(EMPTY_IMPACT_VALUE);
    setSearchParams(new URLSearchParams(), { replace: true });
  }, [setSearchParams]);

  const handleSelectNode = React.useCallback(
    (node: GraphNode) => {
      if (repositoryId === undefined || node.file_path === "") {
        return;
      }
      navigate(codeExplorerPath(repositoryId, { path: node.file_path }));
    },
    [navigate, repositoryId],
  );

  /* ---- Guard ----------------------------------------------------------- */

  if (repositoryId === undefined) {
    return (
      <div className="p-6">
        <ErrorState
          title="No repository in the URL"
          description="Impact analysis runs against one repository's indexed graph. Open a repository first."
        />
      </div>
    );
  }

  /* ---- Results column -------------------------------------------------- */

  let results: React.JSX.Element;
  if (request === undefined) {
    results = (
      <EmptyState
        icon={Telescope}
        title="Pick a symbol to see what it touches"
        description="Impact analysis walks the dependency graph backwards from one symbol and reports everything that would have to change with it — callers, endpoints and tests. Start with something you are about to modify."
      />
    );
  } else if (query.isError) {
    results = (
      <ErrorState
        error={query.error}
        title="The blast radius could not be computed"
        description={
          query.error?.isNotFound === true
            ? "That symbol is not in this repository's latest indexed commit. It may have been renamed, or the index may predate it — re-analyse the repository and try again."
            : undefined
        }
        onRetry={() => {
          void query.refetch();
        }}
      />
    );
  } else if (query.data === undefined) {
    results = <ResultsSkeleton />;
  } else {
    results = (
      <ImpactResults
        repositoryId={repositoryId}
        result={query.data}
        requestedDepth={committed.maxDepth}
        isStale={query.isPlaceholderData || query.isFetching}
        onSelectNode={handleSelectNode}
      />
    );
  }

  const shareUrl =
    typeof window === "undefined"
      ? ""
      : `${window.location.origin}${window.location.pathname}${
          impactSearchParams(committed).toString() === ""
            ? ""
            : `?${impactSearchParams(committed).toString()}`
        }`;

  /* ---- Render ---------------------------------------------------------- */

  return (
    <div className="space-y-6 p-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="space-y-1">
          <h1 className="flex items-center gap-2 text-lg font-semibold tracking-tight text-foreground">
            <Radar aria-hidden="true" className="size-5 text-muted-foreground" />
            Change impact
          </h1>
          <p className="max-w-2xl text-sm leading-relaxed text-muted-foreground">
            What breaks if this changes. One symbol in, its whole blast radius out — direct and
            indirect callers, the API endpoints in the fallout, and the tests that cover them.
          </p>
        </div>
        {request === undefined || shareUrl === "" ? null : (
          <CopyButton value={shareUrl} label="Copy a link to this analysis" variant="outline" size="sm">
            <Share2 aria-hidden="true" />
            Copy link
          </CopyButton>
        )}
      </header>

      <div className="grid gap-6 lg:grid-cols-[minmax(0,20rem)_minmax(0,1fr)]">
        {/* Question ------------------------------------------------------- */}
        <aside className="lg:sticky lg:top-6 lg:self-start">
          <Card>
            <CardHeader className="pb-3">
              <CardTitle className="text-sm">The change</CardTitle>
            </CardHeader>
            <CardContent>
              <ImpactForm
                repositoryId={repositoryId}
                value={draft}
                onChange={handleChange}
                onSubmit={handleSubmit}
                onReset={handleReset}
                isRunning={query.isFetching && !query.isPlaceholderData}
                isDirty={isDirty}
              />
            </CardContent>
          </Card>

          {query.data === undefined ? null : (
            <p className="mt-3 px-1 text-[11px] leading-relaxed text-muted-foreground">
              Answered from the repository's latest indexed commit. Depth reached{" "}
              {formatNumber(query.data.max_depth ?? 0)} of {formatNumber(committed.maxDepth)}{" "}
              requested.
            </p>
          )}
        </aside>

        {/* Answer -------------------------------------------------------- */}
        <section aria-label="Impact analysis results" className="min-w-0">
          {results}
        </section>
      </div>
    </div>
  );
}
