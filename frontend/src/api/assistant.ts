/**
 * The repository assistant — `app/api/v1/assistant.py`.
 *
 * Retrieval-augmented Q&A scoped to one repository. Every answer is grounded: the response
 * carries `citations` pointing at the exact files, line ranges and symbols the answer was
 * derived from, and the UI should render them as links rather than trusting the prose.
 *
 * Conversations are server-side. Omit `conversation_id` on the first question and the
 * response echoes the id that was created; pass it back on every later turn to keep the
 * thread.
 */

import { get, post } from "@/api/client";
import { ENDPOINTS } from "@/api/endpoints";
import type {
  AssistantRequest,
  AssistantResponse,
  Conversation,
  ConversationListParams,
  Message,
  MessageListParams,
  UUID,
} from "@/types";

/**
 * How long to wait for an assistant answer (ms).
 *
 * The server's own LLM call is bounded by `llm_timeout_seconds` (60s), and retrieval and
 * prompt assembly happen before it — so the client's default 30s would abort answers that
 * were on their way. This is the one endpoint that needs a longer leash.
 */
const ASSISTANT_TIMEOUT_MS = 75_000;

/**
 * `POST /repositories/{id}/assistant` — ask a question about the repository.
 *
 * `question` is `1..4000` characters. `max_context_symbols` (`1..50`, default 12) bounds
 * how much retrieved code goes into the prompt — raise it for architecture questions,
 * lower it for pointed ones. 429 means the per-organization rate limiter tripped.
 *
 * Returns markdown in `answer`, plus the `citations`, the `model` that served it and the
 * token counts.
 */
export async function ask(
  repositoryId: UUID,
  body: AssistantRequest,
): Promise<AssistantResponse> {
  return post<AssistantResponse>(ENDPOINTS.repositories.assistant(repositoryId), body, {
    timeout: ASSISTANT_TIMEOUT_MS,
  });
}

/**
 * `GET /repositories/{id}/conversations` — the repository's threads, newest first.
 *
 * `mine: true` restricts to the threads this user started; `limit` is `1..100`, default
 * 50. `title` is generated from the opening question.
 */
export async function conversations(
  repositoryId: UUID,
  params?: ConversationListParams,
): Promise<Conversation[]> {
  return get<Conversation[]>(ENDPOINTS.repositories.conversations(repositoryId), { params });
}

/**
 * `GET /conversations/{id}/messages` — the turns of one thread, oldest first.
 *
 * `limit` is `1..500` (default 100) and keeps the **most recent** turns, so a very long
 * thread is trimmed at the front. Assistant turns carry their own `citations`, so a
 * reloaded conversation renders exactly as it did live.
 */
export async function messages(
  conversationId: UUID,
  params?: MessageListParams,
): Promise<Message[]> {
  return get<Message[]>(ENDPOINTS.conversations.messages(conversationId), { params });
}
