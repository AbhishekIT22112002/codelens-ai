/**
 * One turn of the conversation.
 *
 * Three roles, three very different treatments, because they carry different authority:
 *
 * | Role        | Rendering                                                                 |
 * | ----------- | ------------------------------------------------------------------------- |
 * | `user`      | A tinted bubble, right-aligned, **plain text**. Never Markdown.           |
 * | `assistant` | Full width, through `components/common/Markdown`, sources underneath.     |
 * | `system`    | A quiet centred note — provenance, not conversation.                      |
 *
 * ## Why the user's own words are not Markdown
 *
 * The user typed them; rendering them as Markdown would silently eat the asterisks in a glob
 * pattern or the underscores in `__init__` — exactly the characters a developer types when asking
 * about code, and exactly the ones Markdown reads as emphasis. Plain text under
 * `whitespace-pre-wrap` keeps them, and keeps the line breaks too.
 *
 * The assistant's answer *is* Markdown, and it goes through `<Markdown>`, which never uses
 * `dangerouslySetInnerHTML` and allowlists link schemes. That component is the trust boundary
 * for model output; nothing here re-implements any part of it.
 *
 * ## Pending and failed turns
 *
 * An answer takes tens of seconds, so the transcript shows the user's question immediately and
 * a `pending` assistant turn beneath it. A `pending` turn renders the thinking state; a turn
 * with `error` renders the failure in place, so a failed question stays visible above the
 * composer instead of vanishing and leaving the reader unsure whether it was sent.
 */

import { AlertTriangle, Sparkles, User } from "lucide-react";
import * as React from "react";

import { Markdown } from "@/components/common/Markdown";
import { TimeAgo } from "@/components/common/TimeAgo";
import { Skeleton } from "@/components/ui/skeleton";
import { formatDuration, formatNumber } from "@/lib/format";
import { cn } from "@/lib/utils";
import { CitationList } from "@/features/assistant/CitationCard";
import type { Citation, ISODateTime, MessageRole, UUID } from "@/types";

/* -------------------------------------------------------------------------- */
/* Transcript contract                                                        */
/* -------------------------------------------------------------------------- */

/**
 * A turn in the rendered transcript.
 *
 * A superset of the API's `Message`, so a persisted turn can be passed straight through, plus
 * three client-only fields for a turn that has not been persisted yet. `took_ms` comes from
 * `AssistantResponse`, which `Message` does not carry.
 *
 * **Shared contract** with `ChatPanel`, which builds these.
 */
export interface ChatMessage {
  /** Stable key. The server's `message_id` once persisted, a client id before that. */
  id: string;
  role: MessageRole;
  content: string;
  citations?: Citation[];
  created_at?: ISODateTime | null;
  model?: string | null;
  tokens_in?: number;
  tokens_out?: number;
  /** End-to-end server time for this answer, from `AssistantResponse.took_ms`. */
  took_ms?: number;
  /** Client-only: the request is still in flight, so there is no content yet. */
  pending?: boolean;
  /** Client-only: the request failed, and this is what to tell the reader. */
  error?: string | null;
}

/* -------------------------------------------------------------------------- */
/* Avatar                                                                     */
/* -------------------------------------------------------------------------- */

function RoleAvatar({ role }: { role: MessageRole }): React.JSX.Element {
  const isAssistant = role === "assistant";
  return (
    <span
      aria-hidden="true"
      className={cn(
        "mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-md border",
        isAssistant
          ? "border-primary/30 bg-primary/10 text-primary"
          : "border-border bg-muted text-muted-foreground",
      )}
    >
      {isAssistant ? <Sparkles className="size-3.5" /> : <User className="size-3.5" />}
    </span>
  );
}

/* -------------------------------------------------------------------------- */
/* Thinking                                                                   */
/* -------------------------------------------------------------------------- */

/**
 * The in-flight state: skeleton lines in the shape of the answer that is coming.
 *
 * Skeletons rather than a spinner, and one honest line of text saying what is happening —
 * retrieval then generation is a ten-to-forty-second operation and silence reads as a hang.
 */
function ThinkingBody(): React.JSX.Element {
  return (
    <div className="space-y-2" role="status" aria-live="polite" aria-busy="true">
      <span className="sr-only">Retrieving code and generating an answer</span>
      <p className="text-sm text-muted-foreground">Reading the repository…</p>
      <Skeleton className="h-3.5 w-[92%]" />
      <Skeleton className="h-3.5 w-[78%]" />
      <Skeleton className="h-3.5 w-[64%]" />
    </div>
  );
}

/* -------------------------------------------------------------------------- */
/* Component                                                                  */
/* -------------------------------------------------------------------------- */

/** Props for {@link MessageBubble}. */
export interface MessageBubbleProps {
  /** The turn to render. */
  message: ChatMessage;
  /** Owning repository, forwarded to the citations so each one links into the explorer. */
  repositoryId?: UUID;
  /** Render the model, token counts and latency under an assistant answer. Default `true`. */
  showMeta?: boolean;
  className?: string;
}

export function MessageBubble({
  message,
  repositoryId,
  showMeta = true,
  className,
}: MessageBubbleProps): React.JSX.Element {
  const { role } = message;

  /* -- system ---------------------------------------------------------- */
  if (role === "system") {
    return (
      <div className={cn("px-2 py-1 text-center", className)}>
        <p className="text-xs italic leading-relaxed text-muted-foreground">{message.content}</p>
      </div>
    );
  }

  /* -- user ------------------------------------------------------------ */
  if (role === "user") {
    return (
      <article
        aria-label="Your question"
        className={cn("flex justify-end gap-2 pl-6", className)}
      >
        <div className="min-w-0 max-w-[46rem] rounded-lg rounded-br-sm border border-border bg-secondary px-3 py-2">
          {/* Plain text: a glob or a dunder was typed literally and must stay literal. */}
          <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-secondary-foreground">
            {message.content}
          </p>
        </div>
        <RoleAvatar role="user" />
      </article>
    );
  }

  /* -- assistant ------------------------------------------------------- */
  const hasError = typeof message.error === "string" && message.error !== "";
  const tokensIn = message.tokens_in ?? 0;
  const tokensOut = message.tokens_out ?? 0;
  const hasTokens = tokensIn > 0 || tokensOut > 0;
  const hasModel = message.model != null && message.model !== "";
  const hasTook = typeof message.took_ms === "number" && message.took_ms > 0;
  const metaVisible = showMeta && !message.pending && !hasError && (hasModel || hasTokens || hasTook);

  return (
    <article aria-label="Assistant answer" className={cn("flex gap-2 pr-6", className)}>
      <RoleAvatar role="assistant" />

      <div className="min-w-0 flex-1 space-y-3">
        {message.pending === true ? (
          <ThinkingBody />
        ) : hasError ? (
          <div
            role="alert"
            className="flex items-start gap-2 rounded-md border border-destructive/25 bg-destructive/5 px-2.5 py-2"
          >
            <AlertTriangle
              aria-hidden="true"
              className="mt-px size-4 shrink-0 text-destructive"
            />
            <p className="text-sm leading-relaxed text-foreground">{message.error}</p>
          </div>
        ) : (
          <>
            <Markdown content={message.content} emptyText="The assistant returned no answer." />
            {/* Always rendered, empty or not: an ungrounded answer must not look grounded. */}
            <CitationList citations={message.citations} repositoryId={repositoryId} />
          </>
        )}

        {metaVisible ? (
          <p className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-muted-foreground">
            {hasModel ? <span className="font-mono">{message.model}</span> : null}
            {hasTook ? (
              <>
                <span aria-hidden="true" className="opacity-40">
                  ·
                </span>
                <span className="tabular-nums">{formatDuration(message.took_ms)}</span>
              </>
            ) : null}
            {hasTokens ? (
              <>
                <span aria-hidden="true" className="opacity-40">
                  ·
                </span>
                <span className="tabular-nums">
                  {`${formatNumber(tokensIn)} in / ${formatNumber(tokensOut)} out`}
                  <span className="sr-only"> tokens</span>
                </span>
              </>
            ) : null}
            {message.created_at == null ? null : (
              <>
                <span aria-hidden="true" className="opacity-40">
                  ·
                </span>
                <TimeAgo value={message.created_at} className="tabular-nums" />
              </>
            )}
          </p>
        ) : null}
      </div>
    </article>
  );
}
MessageBubble.displayName = "MessageBubble";

export default MessageBubble;
