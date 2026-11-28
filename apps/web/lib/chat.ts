/**
 * Phase 7 customer chat client: typed contracts, the SSE stream reader,
 * and the request-identity reducer that makes stale events harmless.
 *
 * The backend is authoritative. This module never decides authorization
 * and never renders model output as HTML.
 */

import { SseParser, type SseEvent } from "./sse";

export const CHAT_API_URL =
  process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";

export type FeedbackRating = -1 | 1;

export type ChatCitation = {
  number: number;
  chunk_id: string;
  document_id: string;
  document_title: string;
  chunk_index: number;
};

export type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  citations: ChatCitation[];
  created_at: string;
  feedback_rating: FeedbackRating | null;
  client_message_id: string | null;
  reply_to_message_id: string | null;
  /** Local-only marker for an unconfirmed optimistic message. */
  optimistic?: boolean;
};

export type Conversation = {
  id: string;
  title: string | null;
  created_at: string;
  updated_at: string;
};

export type ChatEvent =
  | { type: "conversation"; conversation: Conversation }
  | { type: "user_message"; message: ChatMessage }
  | { type: "status"; stage: string }
  | { type: "assistant_message"; message: ChatMessage }
  | {
      type: "done";
      conversation_id: string;
      user_message_id: string;
      assistant_message_id: string;
    }
  | { type: "error"; code: string; message: string };

export class ChatApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ChatApiError";
    this.status = status;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

function parseCitations(value: unknown): ChatCitation[] {
  if (!Array.isArray(value)) {
    return [];
  }

  return value.filter(
    (item): item is ChatCitation =>
      isRecord(item) &&
      typeof item.number === "number" &&
      typeof item.chunk_id === "string" &&
      typeof item.document_id === "string" &&
      typeof item.document_title === "string" &&
      typeof item.chunk_index === "number",
  );
}

export function parseMessage(value: unknown): ChatMessage | null {
  if (
    !isRecord(value) ||
    typeof value.id !== "string" ||
    (value.role !== "user" && value.role !== "assistant") ||
    typeof value.content !== "string"
  ) {
    return null;
  }

  const rating = value.feedback_rating;
  if (rating !== null && rating !== -1 && rating !== 1) {
    return null;
  }

  return {
    id: value.id,
    role: value.role,
    content: value.content,
    citations: parseCitations(value.citations),
    created_at:
      typeof value.created_at === "string" ? value.created_at : "",
    feedback_rating: rating,
    client_message_id:
      typeof value.client_message_id === "string"
        ? value.client_message_id
        : null,
    reply_to_message_id:
      typeof value.reply_to_message_id === "string"
        ? value.reply_to_message_id
        : null,
  };
}

/**
 * Convert one raw SSE frame into a typed chat event. Malformed or
 * unknown frames return null and are ignored: a broken frame can never
 * fabricate a message.
 */
export function parseChatEvent(raw: SseEvent): ChatEvent | null {
  let payload: unknown;

  try {
    payload = JSON.parse(raw.data);
  } catch {
    return null;
  }

  if (!isRecord(payload)) {
    return null;
  }

  switch (raw.event) {
    case "conversation": {
      if (
        typeof payload.id !== "string" ||
        typeof payload.created_at !== "string" ||
        typeof payload.updated_at !== "string"
      ) {
        return null;
      }

      return {
        type: "conversation",
        conversation: {
          id: payload.id,
          title:
            typeof payload.title === "string" ? payload.title : null,
          created_at: payload.created_at,
          updated_at: payload.updated_at,
        },
      };
    }
    case "user_message":
    case "assistant_message": {
      const message = parseMessage(payload);
      if (message === null) {
        return null;
      }

      if (
        (raw.event === "user_message" && message.role !== "user") ||
        (raw.event === "assistant_message" && message.role !== "assistant")
      ) {
        return null;
      }

      return { type: raw.event, message };
    }
    case "status":
      return typeof payload.stage === "string"
        ? { type: "status", stage: payload.stage }
        : null;
    case "done":
      return typeof payload.conversation_id === "string" &&
        typeof payload.user_message_id === "string" &&
        typeof payload.assistant_message_id === "string"
        ? {
            type: "done",
            conversation_id: payload.conversation_id,
            user_message_id: payload.user_message_id,
            assistant_message_id: payload.assistant_message_id,
          }
        : null;
    case "error":
      return typeof payload.code === "string" &&
        typeof payload.message === "string"
        ? {
            type: "error",
            code: payload.code,
            message: payload.message,
          }
        : null;
    default:
      return null;
  }
}

// ---------------------------------------------------------------------------
// Request-identity reducer
// ---------------------------------------------------------------------------

export type ChatStatus =
  | "idle"
  | "sending"
  | "streaming"
  | "done"
  | "error"
  | "interrupted";

export type ChatState = {
  activeRequestId: string | null;
  conversationId: string | null;
  messages: ChatMessage[];
  status: ChatStatus;
  error: string | null;
  terminal: boolean;
};

export const initialChatState: ChatState = {
  activeRequestId: null,
  conversationId: null,
  messages: [],
  status: "idle",
  error: null,
  terminal: false,
};

export type ChatAction =
  | {
      type: "start";
      requestId: string;
      conversationId: string;
      optimistic: ChatMessage;
    }
  | { type: "event"; requestId: string; event: ChatEvent }
  | { type: "eof"; requestId: string }
  | { type: "fail"; requestId: string; message: string }
  | {
      type: "history";
      conversationId: string;
      messages: ChatMessage[];
      append: boolean;
    }
  | {
      type: "feedback";
      messageId: string;
      rating: FeedbackRating;
    }
  | { type: "reset" };

function upsertMessage(
  messages: ChatMessage[],
  incoming: ChatMessage,
): ChatMessage[] {
  const index = messages.findIndex(
    (message) =>
      message.id === incoming.id ||
      ((message.optimistic || incoming.optimistic) &&
        incoming.client_message_id !== null &&
        message.client_message_id === incoming.client_message_id),
  );

  if (index === -1) {
    return [...messages, incoming];
  }

  if (incoming.optimistic && !messages[index].optimistic) {
    return messages;
  }

  const next = messages.slice();
  next[index] = incoming;
  return next;
}

function mergeHistory(
  state: ChatState,
  incoming: ChatMessage[],
  append: boolean,
): ChatMessage[] {
  const serverClientIds = new Set(
    incoming
      .map((message) => message.client_message_id)
      .filter((value): value is string => value !== null),
  );

  const pendingOptimistic = state.messages.filter(
    (message) =>
      message.optimistic &&
      message.client_message_id !== null &&
      !serverClientIds.has(message.client_message_id),
  );

  const base = append
    ? [
        ...incoming,
        ...state.messages.filter(
          (message) =>
            !(
              message.optimistic &&
              message.client_message_id !== null &&
              serverClientIds.has(message.client_message_id)
            ),
        ),
      ]
    : [...incoming, ...pendingOptimistic];

  const seen = new Set<string>();
  const merged: ChatMessage[] = [];

  for (const message of base) {
    if (seen.has(message.id)) {
      continue;
    }
    seen.add(message.id);
    merged.push(message);
  }

  return merged;
}

export function chatReducer(state: ChatState, action: ChatAction): ChatState {
  switch (action.type) {
    case "reset":
      return initialChatState;

    case "start": {
      // At most one *active* logical send. A second start while a
      // request is live is ignored, never merged; a request that has
      // already reached a terminal state no longer blocks a new one.
      if (state.activeRequestId !== null && !state.terminal) {
        return state;
      }

      return {
        activeRequestId: action.requestId,
        conversationId: action.conversationId,
        messages: upsertMessage(state.messages, action.optimistic),
        status: "sending",
        error: null,
        terminal: false,
      };
    }

    case "event": {
      // Late events from an older request never touch newer state.
      if (
        state.activeRequestId !== action.requestId ||
        state.terminal
      ) {
        return state;
      }

      const event = action.event;

      switch (event.type) {
        case "conversation":
          return {
            ...state,
            conversationId: event.conversation.id,
          };

        case "user_message":
        case "assistant_message":
          return {
            ...state,
            messages: upsertMessage(state.messages, event.message),
            status: "streaming",
          };

        case "status":
          return { ...state, status: "streaming" };

        case "done":
          return {
            ...state,
            status: "done",
            terminal: true,
            error: null,
          };

        case "error":
          return {
            ...state,
            status: "error",
            terminal: true,
            error: event.message,
          };
      }

      return state;
    }

    case "eof": {
      if (
        state.activeRequestId !== action.requestId ||
        state.terminal
      ) {
        return state;
      }

      return {
        ...state,
        status: "interrupted",
        terminal: true,
        error:
          "The connection ended before the answer completed. Reload to see the saved history.",
      };
    }

    case "fail": {
      if (
        state.activeRequestId !== action.requestId ||
        state.terminal
      ) {
        return state;
      }

      return {
        ...state,
        status: "error",
        terminal: true,
        error: action.message,
      };
    }

    case "history":
      return {
        ...state,
        conversationId: action.conversationId,
        messages: mergeHistory(state, action.messages, action.append),
      };

    case "feedback":
      return {
        ...state,
        messages: state.messages.map((message) =>
          message.id === action.messageId
            ? { ...message, feedback_rating: action.rating }
            : message,
        ),
      };

    default:
      return state;
  }
}

// ---------------------------------------------------------------------------
// HTTP
// ---------------------------------------------------------------------------

type FetchLike = (
  input: string,
  init: RequestInit,
) => Promise<Response>;

function authHeaders(token: string): HeadersInit {
  return {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  };
}

async function readError(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string") {
      return body.detail;
    }
  } catch {
    // Fall through to a generic message: never surface raw transport text.
  }

  return "The request could not be completed.";
}

async function requestJson<T>(
  path: string,
  token: string,
  init: RequestInit = {},
  fetchImpl: FetchLike = fetch,
): Promise<T> {
  const response = await fetchImpl(`${CHAT_API_URL}${path}`, {
    ...init,
    headers: authHeaders(token),
    cache: "no-store",
  });

  if (!response.ok) {
    throw new ChatApiError(response.status, await readError(response));
  }

  return (await response.json()) as T;
}

export async function listConversations(
  token: string,
  params: { limit?: number; offset?: number } = {},
  fetchImpl: FetchLike = fetch,
): Promise<{ items: Conversation[]; total: number; limit: number; offset: number }> {
  const search = new URLSearchParams();
  if (params.limit !== undefined) {
    search.set("limit", String(params.limit));
  }
  if (params.offset !== undefined && params.offset > 0) {
    search.set("offset", String(params.offset));
  }

  const query = search.toString();
  return requestJson(`/conversations${query ? `?${query}` : ""}`, token, {}, fetchImpl);
}

export async function getMessages(
  token: string,
  conversationId: string,
  params: { limit?: number; offset?: number } = {},
  fetchImpl: FetchLike = fetch,
): Promise<{ items: ChatMessage[]; total: number; limit: number; offset: number }> {
  const search = new URLSearchParams();
  if (params.limit !== undefined) {
    search.set("limit", String(params.limit));
  }
  if (params.offset !== undefined && params.offset > 0) {
    search.set("offset", String(params.offset));
  }

  const query = search.toString();
  const body = await requestJson<{
    items: unknown[];
    total: number;
    limit: number;
    offset: number;
  }>(
    `/conversations/${conversationId}/messages${query ? `?${query}` : ""}`,
    token,
    {},
    fetchImpl,
  );

  return {
    ...body,
    items: body.items
      .map((item) => parseMessage(item))
      .filter((item): item is ChatMessage => item !== null),
  };
}

export async function setFeedback(
  token: string,
  messageId: string,
  rating: FeedbackRating,
  fetchImpl: FetchLike = fetch,
): Promise<{ message_id: string; rating: FeedbackRating }> {
  return requestJson(
    `/messages/${messageId}/feedback`,
    token,
    { method: "POST", body: JSON.stringify({ rating }) },
    fetchImpl,
  );
}

export type StreamChatOptions = {
  token: string;
  conversationId: string;
  clientMessageId: string;
  message: string;
  signal?: AbortSignal;
  fetchImpl?: FetchLike;
};

/**
 * POST one chat send and yield typed events until the stream ends.
 *
 * The caller owns the request identity; this generator only transports
 * frames. It never decides success: an EOF without a terminal event is
 * reported by the reducer as interrupted.
 */
export async function* streamChat(
  options: StreamChatOptions,
): AsyncGenerator<ChatEvent> {
  const fetchImpl = options.fetchImpl ?? fetch;
  const response = await fetchImpl(
    `${CHAT_API_URL}/conversations/${options.conversationId}/messages`,
    {
      method: "POST",
      headers: authHeaders(options.token),
      body: JSON.stringify({
        client_message_id: options.clientMessageId,
        message: options.message,
      }),
      cache: "no-store",
      signal: options.signal,
    },
  );

  if (!response.ok) {
    throw new ChatApiError(response.status, await readError(response));
  }

  if (response.body === null) {
    throw new ChatApiError(0, "The answer stream is unavailable.");
  }

  const reader = response.body.getReader();
  const parser = new SseParser();

  try {
    while (true) {
      const { done, value } = await reader.read();

      if (done) {
        break;
      }

      if (value === undefined) {
        continue;
      }

      for (const raw of parser.push(value)) {
        const event = parseChatEvent(raw);

        if (event !== null) {
          yield event;
        }
      }
    }

    parser.end();
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
