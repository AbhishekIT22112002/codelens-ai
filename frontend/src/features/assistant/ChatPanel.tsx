/**
 * The conversation itself: transcript, composer, and the bookkeeping between them.
 *
 * ## Why there is an overlay
 *
 * Conversations are server-side and an answer takes **tens of seconds** (`api/assistant.ts`
 * allows 75s for the one call). Waiting for `GET /conversations/{id}/messages` to refetch before
 * showing anything would leave the reader looking at an unchanged screen for half a minute after
 * pressing send, unsure whether it went through.
 *
 * So one exchange at a time lives in local state — the user's question, then a `pending`
 * assistant turn, then the real answer — and is rendered *after* the server's messages. When the
 * refetch triggered by {@link useAskAssistant} comes back carrying both turns, the overlay is
 * dropped and the server's copy is all that remains. Exactly one exchange is ever held, and the
 * hand-off is driven by the server's own message count, so a turn can never be shown twice.
 *
 * A failed exchange keeps its overlay: the request did not persist, so the server has nothing to
 * replace it with, and the question must stay on screen rather than vanishing.
 *
 * ## Context budget
 *
 * `max_context_symbols` (1–50, default 12) bounds how much retrieved code goes into the prompt.
 * It is exposed because the right value genuinely differs by question — "where is X defined"
 * wants a tight context and answers faster, "how does a request flow end to end" needs a broad
 * one — and hiding it would make the assistant look worse than it is at architecture questions.
 *
 * @example
 * <ChatPanel
 *   repositoryId={repoId}
 *   conversationId={conversationId}
 *   onConversationChange={setConversationId}
 * />
 */

import { CornerDownLeft, Send, Sparkles } from "lucide-react";
import * as React from "react";

import { ApiRequestError } from "@/api/client";
import { ErrorState } from "@/components/common/ErrorState";
import { PALETTE_SHORTCUT_KEYS } from "@/components/layout/CommandPalette";
import { Button } from "@/components/ui/button";
import { Kbd, KbdGroup } from "@/components/ui/kbd";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { SimpleTooltip } from "@/components/ui/tooltip";
import { MessageBubble, type ChatMessage } from "@/features/assistant/MessageBubble";
import { SuggestedQuestions } from "@/features/assistant/SuggestedQuestions";
import { useAskAssistant, useConversationMessages } from "@/hooks/useAssistant";
import { formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Constants                                                                  */
/* -------------------------------------------------------------------------- */

/** `AssistantRequest.question` is `1..4000` characters — enforced here so the API never 422s. */
const MAX_QUESTION_LENGTH = 4000;

/** Show the character counter only once it starts to matter. */
const COUNTER_VISIBLE_FROM = MAX_QUESTION_LENGTH - 500;

/** Turns kept by `GET /conversations/{id}/messages`. The endpoint caps `limit` at 500. */
const MESSAGE_LIMIT = 200;

/** `max_context_symbols` presets. The API accepts `1..50` and defaults to 12. */
const CONTEXT_PRESETS: readonly { value: string; label: string; hint: string }[] = [
  { value: "6", label: "Focused", hint: "6 symbols — fastest, for a pointed question" },
  { value: "12", label: "Balanced", hint: "12 symbols — the server default" },
  { value: "24", label: "Broad", hint: "24 symbols — for architecture questions" },
  { value: "40", label: "Exhaustive", hint: "40 symbols — slowest, widest context" },
];

const DEFAULT_CONTEXT = "12";

/** The platform's send modifier, borrowed from the palette so both agree on ⌘ vs Ctrl. */
const SEND_MODIFIER = PALETTE_SHORTCUT_KEYS[0] ?? "Ctrl";

/* -------------------------------------------------------------------------- */
/* Overlay state                                                              */
/* -------------------------------------------------------------------------- */

/** The one in-flight (or just-failed) exchange, rendered after the server's messages. */
interface Overlay {
  /** Server message count when this exchange started — the hand-off watermark. */
  readonly base: number;
  readonly turns: readonly ChatMessage[];
}

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Props for {@link ChatPanel}. */
export interface ChatPanelProps {
  /** Repository the questions are scoped to. Nothing can be asked without it. */
  repositoryId: UUID | undefined;
  /** Thread to continue. Omit for a new one; the server's id arrives via `onConversationChange`. */
  conversationId?: UUID | null;
  /** Called with the conversation id the server used — always on the opening turn. */
  onConversationChange?: (conversationId: UUID) => void;
  /** Extra sentence under the suggestions on an empty thread. */
  emptyStateDescription?: string | null;
  className?: string;
}

export function ChatPanel({
  repositoryId,
  conversationId,
  onConversationChange,
  emptyStateDescription,
  className,
}: ChatPanelProps): React.JSX.Element {
  const [draft, setDraft] = React.useState("");
  const [contextSize, setContextSize] = React.useState(DEFAULT_CONTEXT);
  const [overlay, setOverlay] = React.useState<Overlay | null>(null);

  const exchangeRef = React.useRef(0);
  const viewportRef = React.useRef<HTMLDivElement | null>(null);
  const composerRef = React.useRef<HTMLTextAreaElement | null>(null);

  const messagesQuery = useConversationMessages(conversationId ?? undefined, {
    limit: MESSAGE_LIMIT,
  });
  const ask = useAskAssistant();

  // Held as the query's own reference rather than `?? []`, so the memo below is not
  // invalidated by a fresh empty array on every render.
  const serverMessages = messagesQuery.data;
  const serverCount = serverMessages?.length ?? 0;

  // Switching threads discards the previous thread's overlay during render rather than in an
  // effect, so no frame ever shows thread A's pending turn under thread B's transcript.
  const previousConversationRef = React.useRef<UUID | null>(conversationId ?? null);
  if (previousConversationRef.current !== (conversationId ?? null)) {
    previousConversationRef.current = conversationId ?? null;
    if (overlay !== null && !ask.isPending) {
      setOverlay(null);
    }
  }

  /* -- hand the overlay back to the server ----------------------------- */
  React.useEffect(() => {
    if (overlay === null || ask.isPending) {
      return;
    }
    const settled = overlay.turns.every((turn) => turn.pending !== true);
    const failed = overlay.turns.some(
      (turn) => typeof turn.error === "string" && turn.error !== "",
    );
    // A failed exchange was never persisted, so there is nothing to hand over to.
    if (!settled || failed) {
      return;
    }
    if (serverCount >= overlay.base + overlay.turns.length) {
      setOverlay(null);
    }
  }, [overlay, ask.isPending, serverCount]);

  const turns: ChatMessage[] = React.useMemo(
    () => [...(serverMessages ?? []), ...(overlay?.turns ?? [])],
    [serverMessages, overlay],
  );

  /* -- keep the newest turn in view ------------------------------------ */
  React.useEffect(() => {
    const viewport = viewportRef.current;
    if (viewport === null) {
      return;
    }
    viewport.scrollTop = viewport.scrollHeight;
  }, [turns.length, ask.isPending]);

  /* -- sending --------------------------------------------------------- */
  const canSend = repositoryId !== undefined && !ask.isPending;

  const send = React.useCallback(
    (rawQuestion: string) => {
      const question = rawQuestion.trim().slice(0, MAX_QUESTION_LENGTH);
      if (question === "" || repositoryId === undefined || ask.isPending) {
        return;
      }

      exchangeRef.current += 1;
      const exchange = exchangeRef.current;
      const pendingId = `local-answer-${String(exchange)}`;

      setOverlay({
        base: serverCount,
        turns: [
          { id: `local-question-${String(exchange)}`, role: "user", content: question },
          { id: pendingId, role: "assistant", content: "", pending: true },
        ],
      });
      setDraft("");

      const replacePending = (answer: ChatMessage): void => {
        setOverlay((current) =>
          current === null
            ? current
            : {
                base: current.base,
                turns: current.turns.map((turn) => (turn.id === pendingId ? answer : turn)),
              },
        );
      };

      ask.mutate(
        {
          repositoryId,
          question,
          conversation_id: conversationId ?? null,
          max_context_symbols: Number.parseInt(contextSize, 10),
        },
        {
          onSuccess: (response) => {
            replacePending({
              id: response.message_id,
              role: "assistant",
              content: response.answer,
              citations: response.citations,
              model: response.model,
              tokens_in: response.tokens_in,
              tokens_out: response.tokens_out,
              took_ms: response.took_ms,
            });
            // The opening turn created the thread; tell the page which id it lives under.
            if (response.conversation_id !== conversationId) {
              onConversationChange?.(response.conversation_id);
            }
          },
          onError: (error) => {
            replacePending({
              id: pendingId,
              role: "assistant",
              content: "",
              error: ApiRequestError.from(error).message,
            });
          },
        },
      );
    },
    [ask, conversationId, contextSize, onConversationChange, repositoryId, serverCount],
  );

  const handleKeyDown = (event: React.KeyboardEvent<HTMLTextAreaElement>): void => {
    // ⌘/Ctrl+Enter sends; a bare Enter inserts a newline, because a question about code often
    // wants a pasted signature or stack trace on its own line.
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      send(draft);
    }
  };

  const handleSuggestion = (question: string): void => {
    send(question);
    composerRef.current?.focus();
  };

  /* -- transcript ------------------------------------------------------ */
  const transcript = ((): React.ReactNode => {
    if (messagesQuery.isLoading) {
      return (
        <div
          className="space-y-6 py-2"
          role="status"
          aria-busy="true"
          aria-label="Loading conversation"
        >
          {[0, 1].map((index) => (
            <div key={index} className="space-y-3">
              <div className="flex justify-end">
                <Skeleton className="h-9 w-64 rounded-lg" />
              </div>
              <div className="flex gap-2">
                <Skeleton className="size-6 shrink-0 rounded-md" />
                <div className="flex-1 space-y-2">
                  <Skeleton className="h-3.5 w-[90%]" />
                  <Skeleton className="h-3.5 w-[72%]" />
                  <Skeleton className="h-16 w-full rounded-md" />
                </div>
              </div>
            </div>
          ))}
        </div>
      );
    }

    if (messagesQuery.isError) {
      return (
        <ErrorState
          error={messagesQuery.error}
          title="Could not load this conversation"
          onRetry={() => {
            void messagesQuery.refetch();
          }}
        />
      );
    }

    if (turns.length === 0) {
      return (
        <SuggestedQuestions
          onSelect={handleSuggestion}
          disabled={!canSend}
          {...(emptyStateDescription === undefined ? {} : { description: emptyStateDescription })}
        />
      );
    }

    return (
      <div className="mx-auto w-full max-w-4xl space-y-6 py-4">
        {turns.map((turn) => (
          <MessageBubble key={turn.id} message={turn} repositoryId={repositoryId} />
        ))}
      </div>
    );
  })();

  const trimmedDraft = draft.trim();
  const overLength = draft.length > MAX_QUESTION_LENGTH;

  return (
    <div className={cn("flex min-h-0 flex-col", className)}>
      <ScrollArea className="min-h-0 flex-1" viewportRef={viewportRef} viewportClassName="px-4">
        {transcript}
      </ScrollArea>

      {/* Composer ------------------------------------------------------ */}
      <div className="shrink-0 border-t border-border bg-card/40 p-3">
        <div className="mx-auto w-full max-w-4xl space-y-2">
          <label htmlFor="assistant-question" className="sr-only">
            Ask a question about this repository
          </label>
          <Textarea
            id="assistant-question"
            ref={composerRef}
            value={draft}
            rows={3}
            maxLength={MAX_QUESTION_LENGTH}
            invalid={overLength}
            disabled={repositoryId === undefined}
            placeholder="Ask about this repository — where something lives, what depends on it, what is risky…"
            onChange={(event) => {
              setDraft(event.target.value);
            }}
            onKeyDown={handleKeyDown}
            className="max-h-56 min-h-[64px] font-normal"
          />

          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <Select value={contextSize} onValueChange={setContextSize}>
                {/* The tooltip wraps the *trigger*, not the `Select` root: `Select` is a plain
                    function component, and `TooltipTrigger asChild` needs a ref. */}
                <SimpleTooltip label="How much retrieved code goes into the prompt">
                  <SelectTrigger
                    aria-label="Context budget"
                    className="h-7 w-[9.5rem] text-xs"
                  >
                    <SelectValue />
                  </SelectTrigger>
                </SimpleTooltip>
                <SelectContent>
                  {CONTEXT_PRESETS.map((preset) => (
                    <SelectItem key={preset.value} value={preset.value}>
                      <span className="flex flex-col">
                        <span>{`${preset.label} context`}</span>
                        <span className="text-xs text-muted-foreground">{preset.hint}</span>
                      </span>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>

              {draft.length >= COUNTER_VISIBLE_FROM ? (
                <span
                  className={cn(
                    "font-mono text-[11px] tabular-nums",
                    overLength ? "text-destructive" : "text-muted-foreground",
                  )}
                >
                  {`${formatNumber(draft.length)} / ${formatNumber(MAX_QUESTION_LENGTH)}`}
                </span>
              ) : null}
            </div>

            <div className="flex items-center gap-2">
              <span className="hidden items-center gap-1 text-[11px] text-muted-foreground sm:flex">
                <KbdGroup>
                  <Kbd>{SEND_MODIFIER}</Kbd>
                  <Kbd>
                    <CornerDownLeft aria-hidden="true" className="size-3" />
                    <span className="sr-only">Enter</span>
                  </Kbd>
                </KbdGroup>
                to send
              </span>
              <Button
                type="button"
                size="sm"
                loading={ask.isPending}
                disabled={!canSend || trimmedDraft === "" || overLength}
                onClick={() => {
                  send(draft);
                }}
              >
                {ask.isPending ? <Sparkles aria-hidden="true" /> : <Send aria-hidden="true" />}
                {ask.isPending ? "Thinking…" : "Ask"}
              </Button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
ChatPanel.displayName = "ChatPanel";

export default ChatPanel;
