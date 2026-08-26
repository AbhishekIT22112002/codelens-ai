/**
 * The repository assistant: grounded, retrieval-augmented Q&A scoped to one repository.
 *
 * Every answer carries `citations` naming the exact files, line ranges and symbols it was
 * derived from. **Render the citations, do not just trust the prose** — that grounding is
 * the difference between this and a chat window, and `answer` is untrusted LLM output that
 * must go through `components/common/Markdown.tsx`.
 *
 * ## Conversations are server-side
 *
 * Omit `conversation_id` on the first question; the response echoes the id that was created.
 * Pass it back on every later turn to keep the thread. {@link useAskAssistant} handles the
 * bookkeeping either way — it invalidates the thread list and the messages of whichever
 * conversation the server used.
 *
 * Conventions are the ones documented at the top of `useRepositories.ts`.
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationResult,
  type UseQueryResult,
} from "@tanstack/react-query";

import { assistant } from "@/api";
import type { ApiRequestError } from "@/api/client";
import { queryKeys } from "@/app/query-keys";
import { toast } from "@/components/ui/toast";
import type {
  AssistantRequest,
  AssistantResponse,
  Conversation,
  ConversationListParams,
  Message,
  MessageListParams,
  UUID,
} from "@/types";

/** Per-call overrides accepted by the assistant *query* hooks. */
export interface AssistantQueryOptions {
  /** Hold the request back even when the id is present. */
  enabled?: boolean;
  /** Override the client-wide 30s staleness window (ms). */
  staleTime?: number;
}

/** Per-call overrides accepted by {@link useAskAssistant}. */
export interface AssistantMutationOptions<TData, TVariables> {
  /** Runs after the cache has been invalidated. */
  onSuccess?: (data: TData, variables: TVariables) => void;
  /**
   * Raise a success toast with this text.
   *
   * Off by default: in a conversation the answer appearing *is* the feedback, and a toast
   * per turn would be noise.
   */
  successMessage?: string | null;
}

/** Stands in for an id that is not known yet; never fetched (see `useRepositories.ts`). */
const ABSENT_ID = "" as UUID;

function hasId(id: UUID | undefined | null): id is UUID {
  return typeof id === "string" && id !== "";
}

/* ========================================================================== */
/* Reads                                                                      */
/* ========================================================================== */

/**
 * `GET /repositories/{id}/conversations` — the repository's threads, newest first.
 *
 * `mine: true` restricts to threads this user started; `limit` is `1..100` (default 50).
 * `title` is generated from the opening question.
 */
export function useConversations(
  repositoryId: UUID | undefined,
  params?: ConversationListParams,
  options: AssistantQueryOptions = {},
): UseQueryResult<Conversation[], ApiRequestError> {
  const id = repositoryId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.conversations(id, params),
    queryFn: () => assistant.conversations(id, params),
    enabled: hasId(repositoryId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/**
 * `GET /conversations/{id}/messages` — the turns of one thread, oldest first.
 *
 * `limit` is `1..500` (default 100) and keeps the **most recent** turns, so a very long
 * thread is trimmed at the front, not the back. Assistant turns carry their own `citations`,
 * so a reloaded conversation renders exactly as it did live.
 */
export function useConversationMessages(
  conversationId: UUID | undefined,
  params?: MessageListParams,
  options: AssistantQueryOptions = {},
): UseQueryResult<Message[], ApiRequestError> {
  const id = conversationId ?? ABSENT_ID;
  return useQuery({
    queryKey: queryKeys.conversations.messages(id, params),
    queryFn: () => assistant.messages(id, params),
    enabled: hasId(conversationId) && (options.enabled ?? true),
    staleTime: options.staleTime,
  });
}

/* ========================================================================== */
/* Ask                                                                        */
/* ========================================================================== */

/** Variables for {@link useAskAssistant}. */
export interface AskAssistantVariables extends AssistantRequest {
  /** Repository the question is scoped to. */
  repositoryId: UUID;
}

/**
 * `POST /repositories/{id}/assistant` — ask a question about the repository.
 *
 * `question` is `1..4000` characters. `max_context_symbols` (`1..50`, default 12) bounds how
 * much retrieved code goes into the prompt — raise it for architecture questions, lower it
 * for pointed ones. 429 means the per-organization rate limiter tripped.
 *
 * Answers take **tens of seconds** (the API layer allows 75s for this one call), so drive a
 * pending turn from `isPending` and render the user's own question optimistically rather than
 * waiting: the mutation's `variables` are available while it is in flight.
 *
 * @example
 * const ask = useAskAssistant();
 * ask.mutate({ repositoryId, question, conversation_id: conversationId });
 * // ask.isPending, ask.variables?.question → the optimistic user turn
 */
export function useAskAssistant(
  options: AssistantMutationOptions<AssistantResponse, AskAssistantVariables> = {},
): UseMutationResult<AssistantResponse, ApiRequestError, AskAssistantVariables> {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ repositoryId, ...body }: AskAssistantVariables) =>
      assistant.ask(repositoryId, body),
    meta: { errorMessage: "The assistant could not answer that question." },
    onSuccess: (response, variables) => {
      // The thread list carries `message_count` and `updated_at`, and a first question
      // creates a thread that is not in the list at all.
      void queryClient.invalidateQueries({
        queryKey: queryKeys.conversations.listsForRepository(variables.repositoryId),
      });
      // `response.conversation_id` rather than `variables.conversation_id`: on the opening
      // turn the caller had none, and the server's id is the one the thread lives under.
      void queryClient.invalidateQueries({
        queryKey: queryKeys.conversations.messages(response.conversation_id),
      });

      const message = options.successMessage ?? null;
      if (message !== null) {
        toast.success(message);
      }
      options.onSuccess?.(response, variables);
    },
  });
}
