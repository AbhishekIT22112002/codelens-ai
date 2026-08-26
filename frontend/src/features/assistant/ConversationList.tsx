/**
 * Previous threads for this repository.
 *
 * Conversations are **server-side**: `GET /repositories/{id}/conversations` returns them newest
 * first with a `title` generated from the opening question, so a thread survives a reload and a
 * different machine. That is what makes this list worth having rather than a browser-local
 * history — the questions a team asks about a codebase are institutional knowledge, and the
 * answers carry the citations that were true at the commit they were asked about.
 *
 * ## What it does not do
 *
 * There is no delete and no rename: the API exposes neither (`app/api/v1/assistant.py` has a
 * list and a messages read, nothing else). Rendering a disabled bin icon would only advertise a
 * capability that does not exist, so it is simply absent.
 *
 * `mine` is a filter the endpoint offers; the toggle is exposed because "what did *I* ask" and
 * "what has anyone asked" are both useful, and the second is how a new team member finds out
 * what has already been explained.
 */

import { MessageSquare, MessagesSquare, Plus } from "lucide-react";
import * as React from "react";

import { EmptyState } from "@/components/common/EmptyState";
import { ErrorState } from "@/components/common/ErrorState";
import { TimeAgo } from "@/components/common/TimeAgo";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Skeleton } from "@/components/ui/skeleton";
import { useConversations } from "@/hooks/useAssistant";
import { formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { UUID } from "@/types";

/** How many threads to fetch. The endpoint caps `limit` at 100. */
const CONVERSATION_LIMIT = 50;

/** Props for {@link ConversationList}. */
export interface ConversationListProps {
  /** Repository whose threads to list. Nothing is fetched until it is known. */
  repositoryId: UUID | undefined;
  /** The thread currently open, highlighted in the list. */
  activeConversationId?: UUID | null;
  /** Called with the thread the reader picked. */
  onSelect: (conversationId: UUID) => void;
  /** Called by the "New question" button. Omit to hide it. */
  onNewConversation?: () => void;
  /** Restrict to threads this user started. Default `false`. */
  mine?: boolean;
  className?: string;
}

export function ConversationList({
  repositoryId,
  activeConversationId,
  onSelect,
  onNewConversation,
  mine = false,
  className,
}: ConversationListProps): React.JSX.Element {
  const query = useConversations(repositoryId, { mine, limit: CONVERSATION_LIMIT });
  const conversations = query.data ?? [];

  const body = ((): React.ReactNode => {
    if (query.isLoading) {
      return (
        <div className="space-y-1.5 p-2" role="status" aria-busy="true" aria-label="Loading conversations">
          {[0, 1, 2, 3].map((index) => (
            <div key={index} className="space-y-1.5 rounded-md border border-border p-2.5">
              <Skeleton className={cn("h-3.5", index % 2 === 0 ? "w-[86%]" : "w-[68%]")} />
              <Skeleton className="h-3 w-20" />
            </div>
          ))}
        </div>
      );
    }

    if (query.isError) {
      return (
        <ErrorState
          size="sm"
          bordered={false}
          error={query.error}
          title="Could not load conversations"
          onRetry={() => {
            void query.refetch();
          }}
        />
      );
    }

    if (conversations.length === 0) {
      return (
        <EmptyState
          size="sm"
          bordered={false}
          icon={MessagesSquare}
          title={mine ? "You have not asked anything yet" : "No conversations yet"}
          description="Ask a question and the thread will be kept here for the whole team."
        />
      );
    }

    return (
      <ScrollArea className="h-full" viewportClassName="p-2">
        <ul className="space-y-1">
          {conversations.map((conversation) => {
            const isActive = conversation.id === activeConversationId;
            const count = conversation.message_count ?? 0;
            return (
              <li key={conversation.id}>
                <button
                  type="button"
                  aria-current={isActive ? "true" : undefined}
                  onClick={() => {
                    onSelect(conversation.id);
                  }}
                  className={cn(
                    "flex w-full flex-col items-start gap-1 rounded-md border px-2.5 py-2 text-left transition-colors",
                    "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1 focus-visible:ring-offset-background",
                    isActive
                      ? "border-primary/40 bg-accent"
                      : "border-transparent hover:border-border hover:bg-accent/60",
                  )}
                >
                  <span className="line-clamp-2 text-sm font-medium leading-snug text-foreground">
                    {conversation.title}
                  </span>
                  <span className="flex w-full items-center gap-1.5 text-[11px] text-muted-foreground">
                    <MessageSquare aria-hidden="true" className="size-3 shrink-0" />
                    <span className="tabular-nums">
                      {formatNumber(count)}
                      <span className="sr-only">{count === 1 ? " message" : " messages"}</span>
                    </span>
                    <span aria-hidden="true" className="opacity-40">
                      ·
                    </span>
                    <TimeAgo value={conversation.updated_at} className="truncate" />
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      </ScrollArea>
    );
  })();

  return (
    <div className={cn("flex min-h-0 flex-col", className)}>
      <div className="flex items-center justify-between gap-2 border-b border-border px-3 py-2">
        <h3 className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
          {mine ? "Your conversations" : "Conversations"}
        </h3>
        {onNewConversation === undefined ? null : (
          <Button variant="ghost" size="sm" onClick={onNewConversation}>
            <Plus aria-hidden="true" />
            New
          </Button>
        )}
      </div>
      <div className="min-h-0 flex-1">{body}</div>
    </div>
  );
}
ConversationList.displayName = "ConversationList";

export default ConversationList;
