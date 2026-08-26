/**
 * `/repositories/:repoId/assistant` — the retrieval surface.
 *
 * Two ways to interrogate the same index, side by side, because they answer different shapes of
 * question:
 *
 * - **Ask** — repository-aware Q&A. Retrieval over symbols, vectors and the dependency graph,
 *   then an LLM, then an answer *with its sources*. Good for "how does this work", "what would
 *   break", "where is this handled".
 * - **Search** — the index itself, unmediated. Symbol/keyword matching or embedding search, with
 *   scores. Good for "I know what it is called" and for checking what the assistant had to work
 *   with.
 *
 * They share a route rather than living apart because they are the same question asked at
 * different resolutions, and because the honest answer to a bad assistant reply is often "look at
 * what retrieval actually found". Nothing is hidden behind the LLM.
 *
 * ## State lives in the URL
 *
 * The open thread (`?c=`) and the active view (`?view=`) are query parameters, so a conversation
 * can be pasted into a PR review or a chat and opened by a colleague on the exact thread. Both
 * are written with `replace`, so switching views does not fill the browser's back stack.
 *
 * ## Never-indexed repositories
 *
 * Retrieval has nothing to retrieve until the repository has been indexed once. That is a normal
 * state for a freshly connected repository, so it gets an empty state pointing at the overview's
 * Analyze button rather than a chat box that would answer every question with a shrug.
 */

import { History, MessageSquare, Search as SearchIcon, Sparkles } from "lucide-react";
import * as React from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { LoadingState } from "@/components/common/LoadingState";
import { repositorySectionPath } from "@/components/layout/Sidebar";
import { Button } from "@/components/ui/button";
import { ChatPanel } from "@/features/assistant/ChatPanel";
import { ConversationList } from "@/features/assistant/ConversationList";
import { SearchPage } from "@/features/search/SearchPage";
import { useRepository } from "@/hooks/useRepositories";
import { formatSha } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* URL state                                                                  */
/* -------------------------------------------------------------------------- */

/** Query parameter holding the open conversation id. */
const CONVERSATION_PARAM = "c";

/** Query parameter holding the active view. */
const VIEW_PARAM = "view";

type AssistantView = "ask" | "search";

/* -------------------------------------------------------------------------- */
/* View switch                                                                */
/* -------------------------------------------------------------------------- */

const VIEWS: readonly { value: AssistantView; label: string; icon: typeof Sparkles }[] = [
  { value: "ask", label: "Ask", icon: Sparkles },
  { value: "search", label: "Search", icon: SearchIcon },
];

function ViewSwitch({
  view,
  onChange,
}: {
  view: AssistantView;
  onChange: (view: AssistantView) => void;
}): React.JSX.Element {
  return (
    <div
      role="group"
      aria-label="Assistant view"
      className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-border bg-muted p-1"
    >
      {VIEWS.map((option) => {
        const Icon = option.icon;
        const active = option.value === view;
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={active}
            onClick={() => {
              onChange(option.value);
            }}
            className={cn(
              "inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition-colors",
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
              active
                ? "bg-background text-foreground shadow-sm"
                : "text-muted-foreground hover:text-foreground",
            )}
          >
            <Icon aria-hidden="true" className="size-3.5" />
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Page                                                                       */
/* -------------------------------------------------------------------------- */

export function AssistantPage(): React.JSX.Element {
  const { repoId } = useParams<{ repoId: string }>();
  const repositoryId = repoId as UUID | undefined;

  const [searchParams, setSearchParams] = useSearchParams();
  const conversationId = (searchParams.get(CONVERSATION_PARAM) ?? undefined) as UUID | undefined;
  const view: AssistantView = searchParams.get(VIEW_PARAM) === "search" ? "search" : "ask";

  /** Below `lg` the thread list and the chat share one column. */
  const [mobilePane, setMobilePane] = React.useState<"chat" | "history">("chat");

  const repositoryQuery = useRepository(repositoryId);
  const repository = repositoryQuery.data;

  const updateParams = React.useCallback(
    (mutate: (next: URLSearchParams) => void): void => {
      setSearchParams(
        (previous) => {
          const next = new URLSearchParams(previous);
          mutate(next);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  const selectConversation = React.useCallback(
    (id: UUID): void => {
      updateParams((next) => {
        next.set(CONVERSATION_PARAM, id);
      });
      setMobilePane("chat");
    },
    [updateParams],
  );

  const startNewConversation = React.useCallback((): void => {
    updateParams((next) => {
      next.delete(CONVERSATION_PARAM);
    });
    setMobilePane("chat");
  }, [updateParams]);

  const changeView = React.useCallback(
    (next: AssistantView): void => {
      updateParams((params) => {
        if (next === "ask") {
          params.delete(VIEW_PARAM);
        } else {
          params.set(VIEW_PARAM, next);
        }
      });
    },
    [updateParams],
  );

  /* -- gates ----------------------------------------------------------- */

  if (repositoryId === undefined) {
    return (
      <div className="p-6">
        <EmptyState
          icon={MessageSquare}
          title="No repository selected"
          description="The assistant answers questions about one repository's indexed code."
          action={
            <Button asChild>
              <Link to="/repositories">Choose a repository</Link>
            </Button>
          }
        />
      </div>
    );
  }

  if (repositoryQuery.isLoading) {
    return (
      <div className="p-6">
        <LoadingState variant="panel" rows={6} label="Loading repository" />
      </div>
    );
  }

  if (repositoryQuery.isError) {
    return (
      <div className="p-6">
        <ErrorState
          error={repositoryQuery.error}
          title="Could not load this repository"
          onRetry={() => {
            void repositoryQuery.refetch();
          }}
        />
      </div>
    );
  }

  const indexedSha = repository?.last_indexed_sha ?? repository?.latest_version?.commit_sha ?? null;
  const isIndexed = repository?.last_indexed_at != null || indexedSha !== null;

  if (!isIndexed) {
    return (
      <div className="p-6">
        <EmptyState
          icon={Sparkles}
          title="This repository has not been indexed yet"
          description="The assistant answers from the parsed symbols, the dependency graph and the embedded code chunks of an indexed commit. Run the first analysis and every question here becomes answerable — with citations."
          action={
            <Button asChild>
              <Link to={repositorySectionPath(repositoryId, "")}>Go to the overview</Link>
            </Button>
          }
        />
      </div>
    );
  }

  const groundingNote =
    indexedSha === null
      ? "Answers are grounded in the indexed code, and every one lists the files and lines it came from."
      : `Answers are grounded in ${repository?.full_name ?? "this repository"} at ${formatSha(indexedSha)}, and every one lists the files and lines it came from.`;

  /* -- layout ---------------------------------------------------------- */

  return (
    <div className="flex h-full min-h-[32rem] flex-col">
      {/* Header ------------------------------------------------------- */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 border-b border-border px-4 py-2">
        <div className="flex min-w-0 items-center gap-2">
          <h1 className="text-sm font-medium tracking-tight text-foreground">
            {view === "ask" ? "Repository assistant" : "Repository search"}
          </h1>
          <span className="hidden truncate text-xs text-muted-foreground sm:inline">
            {view === "ask"
              ? "Grounded Q&A over the indexed commit"
              : "Symbol and semantic retrieval over the indexed commit"}
          </span>
        </div>

        <div className="flex items-center gap-2">
          {view === "ask" ? (
            <Button
              variant="outline"
              size="sm"
              className="lg:hidden"
              aria-pressed={mobilePane === "history"}
              onClick={() => {
                setMobilePane((current) => (current === "history" ? "chat" : "history"));
              }}
            >
              <History aria-hidden="true" />
              {mobilePane === "history" ? "Back to chat" : "History"}
            </Button>
          ) : null}
          <ViewSwitch view={view} onChange={changeView} />
        </div>
      </div>

      {/* Body --------------------------------------------------------- */}
      {view === "search" ? (
        <div className="min-h-0 flex-1 overflow-y-auto p-4">
          <SearchPage repositoryId={repositoryId} />
        </div>
      ) : (
        <div className="flex min-h-0 flex-1">
          <aside className="hidden w-64 shrink-0 border-r border-border lg:flex lg:flex-col xl:w-72">
            <ConversationList
              repositoryId={repositoryId}
              activeConversationId={conversationId ?? null}
              onSelect={selectConversation}
              onNewConversation={startNewConversation}
            />
          </aside>

          <div className="flex min-w-0 flex-1 flex-col">
            {mobilePane === "history" ? (
              <ConversationList
                className="lg:hidden"
                repositoryId={repositoryId}
                activeConversationId={conversationId ?? null}
                onSelect={selectConversation}
                onNewConversation={startNewConversation}
              />
            ) : null}
            {/* Hidden rather than unmounted while the mobile history pane is open, so an
                unsent draft and the current transcript survive the detour. */}
            <ChatPanel
              repositoryId={repositoryId}
              conversationId={conversationId ?? null}
              onConversationChange={selectConversation}
              emptyStateDescription={groundingNote}
              className={cn(
                "min-h-0 flex-1",
                mobilePane === "history" && "hidden lg:flex",
              )}
            />
          </div>
        </div>
      )}
    </div>
  );
}
AssistantPage.displayName = "AssistantPage";

export default AssistantPage;
