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

export type ConfirmationOperationType =
  | "create_order"
  | "cancel_order"
  | "initiate_return"
  | "create_ticket";

export type ConfirmationStatus =
  | "pending"
  | "confirmed"
  | "cancelled"
  | "expired"
  | "superseded"
  | "executed"
  | "failed";

export type ConfirmationCard = {
  id: string;
  conversation_id: string;
  user_message_id: string;
  response_message_id: string | null;
  operation_type: ConfirmationOperationType;
  target_resource_id: string | null;
  status: ConfirmationStatus;
  expires_at: string;
  consumed_at: string | null;
  created_at: string;
  db_now: string;
  parameters: Record<string, unknown>;
  display_details: Record<string, unknown> | null;
  receipt: Record<string, unknown> | null;
  outcome: string | null;
};

export type ConfirmationActionPayload = {
  confirmation_id: string;
  decision: "confirm" | "cancel";
  operation_type: ConfirmationOperationType;
  target_resource_id: string | null;
  parameters: Record<string, unknown>;
};

export type ChatEvent =
  | { type: "conversation"; conversation: Conversation }
  | { type: "user_message"; message: ChatMessage }
  | { type: "status"; stage: string }
  | { type: "assistant_message"; message: ChatMessage }
  | { type: "confirmation"; confirmation: ConfirmationCard }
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
    !value.id ||
    (value.role !== "user" && value.role !== "assistant") ||
    typeof value.content !== "string" ||
    typeof value.created_at !== "string" ||
    (value.client_message_id !== null && typeof value.client_message_id !== "string") ||
    (value.reply_to_message_id !== null && typeof value.reply_to_message_id !== "string")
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
    created_at: value.created_at,
    feedback_rating: rating,
    client_message_id: value.client_message_id,
    reply_to_message_id: value.reply_to_message_id,
  };
}

const CONFIRMATION_OPS = new Set<string>([
  "create_order",
  "cancel_order",
  "initiate_return",
  "create_ticket",
]);

const CONFIRMATION_STATUSES = new Set<string>([
  "pending",
  "confirmed",
  "cancelled",
  "expired",
  "superseded",
  "executed",
  "failed",
]);

export function parseConfirmationCard(value: unknown): ConfirmationCard | null {
  if (
    !isRecord(value) ||
    typeof value.id !== "string" ||
    typeof value.conversation_id !== "string" ||
    typeof value.user_message_id !== "string" ||
    (value.response_message_id !== null && value.response_message_id !== undefined && typeof value.response_message_id !== "string") ||
    typeof value.operation_type !== "string" ||
    !CONFIRMATION_OPS.has(value.operation_type) ||
    (value.target_resource_id !== null && value.target_resource_id !== undefined && typeof value.target_resource_id !== "string") ||
    typeof value.status !== "string" ||
    !CONFIRMATION_STATUSES.has(value.status) ||
    typeof value.expires_at !== "string" ||
    typeof value.created_at !== "string" ||
    typeof value.db_now !== "string" ||
    !isRecord(value.parameters)
  ) {
    return null;
  }
  return {
    id: value.id,
    conversation_id: value.conversation_id,
    user_message_id: value.user_message_id,
    response_message_id: typeof value.response_message_id === "string" ? value.response_message_id : null,
    operation_type: value.operation_type as ConfirmationOperationType,
    target_resource_id: typeof value.target_resource_id === "string" ? value.target_resource_id : null,
    status: value.status as ConfirmationStatus,
    expires_at: value.expires_at,
    consumed_at: typeof value.consumed_at === "string" ? value.consumed_at : null,
    created_at: value.created_at,
    db_now: value.db_now,
    parameters: value.parameters,
    display_details: isRecord(value.display_details) ? value.display_details : null,
    receipt: isRecord(value.receipt) ? value.receipt : null,
    outcome: typeof value.outcome === "string" ? value.outcome : null,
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
    case "confirmation": {
      const confirmation = parseConfirmationCard(payload);
      return confirmation ? { type: "confirmation", confirmation } : null;
    }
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
  | "interrupted"
  | "cancelled";

export type ChatState = {
  activeRequestId: string | null;
  conversationId: string | null;
  messages: ChatMessage[];
  status: ChatStatus;
  error: string | null;
  errorCode: string | null;
  errorRetryable: boolean;
  failedClientMessageId: string | null;
  terminal: boolean;
};

export const initialChatState: ChatState = {
  activeRequestId: null,
  conversationId: null,
  messages: [],
  status: "idle",
  error: null,
  errorCode: null,
  errorRetryable: false,
  failedClientMessageId: null,
  terminal: false,
};

const RETRYABLE_SSE_CODES = new Set([
  "generation_timeout",
  "generation_unavailable",
  "provider_capacity",
  "database_unavailable",
  "persistence_failed",
  "internal_error",
]);

export function isRetryableSseCode(code: string): boolean {
  return RETRYABLE_SSE_CODES.has(code);
}

export function isRetryableHttpStatus(status: number): boolean {
  return status === 0 || status === 408 || status === 429 || status >= 500;
}

export type ChatAction =
  | {
      type: "start";
      requestId: string;
      conversationId: string;
      optimistic: ChatMessage;
    }
  | { type: "event"; requestId: string; event: ChatEvent }
  | { type: "eof"; requestId: string }
  | {
      type: "fail";
      requestId: string;
      message: string;
      code?: string;
      retryable?: boolean;
    }
  | { type: "cancel"; requestId: string; message?: string }
  | {
      type: "reconcile";
      requestId: string | null;
      conversationId: string;
      clientMessageId: string | null;
      userMessageId: string;
      assistantMessageId: string;
    }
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

export type ReconcileResult = "reconciled" | "retry" | "aborted";

export async function reconcileInterruptedSend(options: {
  token: string;
  conversationId: string;
  requestId: string | null;
  clientMessageId: string | null;
  userMessageId: string;
  shouldReconcile: boolean;
  pageSize: number;
  fetchMessages: (
    token: string,
    conversationId: string,
    query: { limit: number; offset: number },
  ) => Promise<{ items: ChatMessage[] }>;
  isCurrent: () => boolean;
  dispatch: (action: ChatAction) => void;
}): Promise<ReconcileResult> {
  if (!options.shouldReconcile) {
    return "retry";
  }

  try {
    const latest = await options.fetchMessages(options.token, options.conversationId, {
      limit: options.pageSize,
      offset: 0,
    });
    if (!options.isCurrent()) {
      return "aborted";
    }
    options.dispatch({
      type: "history",
      conversationId: options.conversationId,
      messages: latest.items,
      append: false,
    });
    const persistedUser = latest.items.find(
      (m) =>
        m.role === "user" &&
        !m.optimistic &&
        (m.id === options.userMessageId ||
          (options.clientMessageId !== null &&
            m.client_message_id === options.clientMessageId)),
    );
    const persistedReply = persistedUser
      ? latest.items.find(
          (m) => m.role === "assistant" && m.reply_to_message_id === persistedUser.id,
        )
      : undefined;
    if (persistedUser && persistedReply) {
      options.dispatch({
        type: "reconcile",
        requestId: options.requestId,
        conversationId: options.conversationId,
        clientMessageId: persistedUser.client_message_id ?? options.clientMessageId,
        userMessageId: persistedUser.id,
        assistantMessageId: persistedReply.id,
      });
      return "reconciled";
    }
  } catch {
    // Proceed to idempotent retry with the same client_message_id if reconciliation fails.
  }

  return "retry";
}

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
      if (
        (state.activeRequestId !== null && !state.terminal) ||
        (state.conversationId !== null && state.conversationId !== action.conversationId)
      ) {
        return state;
      }

      return {
        activeRequestId: action.requestId,
        conversationId: action.conversationId,
        messages: upsertMessage(state.messages, action.optimistic),
        status: "sending",
        error: null,
        errorCode: null,
        errorRetryable: false,
        failedClientMessageId: null,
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
          return state;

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
            errorCode: null,
            errorRetryable: false,
            failedClientMessageId: null,
          };

        case "error": {
          const lastUser = [...state.messages].reverse().find((m) => m.role === "user");
          return {
            ...state,
            status: "error",
            terminal: true,
            error: event.message,
            errorCode: event.code,
            errorRetryable: isRetryableSseCode(event.code),
            failedClientMessageId: lastUser?.client_message_id ?? null,
          };
        }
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

      const lastUser = [...state.messages].reverse().find((m) => m.role === "user");
      return {
        ...state,
        status: "interrupted",
        terminal: true,
        error:
          "The connection ended before the answer completed. Retry the last message to recover a saved answer, or reload to see saved history.",
        errorCode: "eof",
        errorRetryable: true,
        failedClientMessageId: lastUser?.client_message_id ?? null,
      };
    }

    case "fail": {
      if (
        state.activeRequestId !== action.requestId ||
        state.terminal
      ) {
        return state;
      }

      const lastUser = [...state.messages].reverse().find((m) => m.role === "user");
      return {
        ...state,
        status: "error",
        terminal: true,
        error: action.message,
        errorCode: action.code ?? "request_failed",
        errorRetryable: action.retryable ?? true,
        failedClientMessageId: lastUser?.client_message_id ?? null,
      };
    }

    case "cancel": {
      if (
        state.activeRequestId !== action.requestId ||
        state.terminal
      ) {
        return state;
      }

      const lastUser = [...state.messages].reverse().find((m) => m.role === "user");
      return {
        ...state,
        status: "cancelled",
        terminal: true,
        error: action.message ?? "Request cancelled.",
        errorCode: "cancelled",
        errorRetryable: true,
        failedClientMessageId: lastUser?.client_message_id ?? null,
      };
    }

    case "reconcile": {
      if (state.conversationId !== action.conversationId) {
        return state;
      }
      if (state.activeRequestId !== null && state.activeRequestId !== action.requestId) {
        return state;
      }
      if (
        state.status !== "interrupted" &&
        state.status !== "error" &&
        state.status !== "cancelled" &&
        !(state.status === "idle" && state.activeRequestId === null)
      ) {
        return state;
      }
      if (
        state.failedClientMessageId !== null &&
        action.clientMessageId !== state.failedClientMessageId
      ) {
        return state;
      }
      const persistedUser = state.messages.find(
        (m) =>
          m.role === "user" &&
          !m.optimistic &&
          m.id === action.userMessageId &&
          (action.clientMessageId === null || m.client_message_id === action.clientMessageId),
      );
      const persistedReply = persistedUser
        ? state.messages.find(
            (m) =>
              m.role === "assistant" &&
              m.id === action.assistantMessageId &&
              m.reply_to_message_id === persistedUser.id,
          )
        : undefined;
      if (!persistedUser || !persistedReply) {
        return state;
      }
      return {
        ...state,
        status: "done",
        terminal: true,
        error: null,
        errorCode: null,
        errorRetryable: false,
        failedClientMessageId: null,
      };
    }

    case "history":
      if (state.conversationId !== null && state.conversationId !== action.conversationId) {
        return state;
      }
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

export async function fetchConfirmations(
  token: string,
  conversationId: string,
  fetchImpl: FetchLike = fetch,
): Promise<ConfirmationCard[]> {
  const data = await requestJson<{ items?: unknown[] }>(
    `/conversations/${encodeURIComponent(conversationId)}/confirmations`,
    token,
    { method: "GET" },
    fetchImpl,
  );
  if (!Array.isArray(data.items)) {
    return [];
  }
  return data.items
    .map((item) => parseConfirmationCard(item))
    .filter((item): item is ConfirmationCard => item !== null);
}

export async function setFeedback(
  token: string,
  messageId: string,
  rating: FeedbackRating,
  fetchImpl: FetchLike = fetch,
): Promise<{ message_id: string; rating: FeedbackRating }> {
  return requestJson(
    `/messages/${encodeURIComponent(messageId)}/feedback`,
    token,
    { method: "POST", body: JSON.stringify({ rating }) },
    fetchImpl,
  );
}

export const DEFAULT_CHAT_TIMEOUT_MS = 90_000;

export class ChatTimeoutError extends Error {
  constructor(message = "The request exceeded its time limit") {
    super(message);
    this.name = "ChatTimeoutError";
  }
}

export type StreamChatOptions = {
  token: string;
  conversationId: string;
  clientMessageId: string;
  message: string;
  productId?: string | null;
  orderId?: string | null;
  confirmation?: ConfirmationActionPayload;
  signal?: AbortSignal;
  timeoutMs?: number;
  fetchImpl?: FetchLike;
};

/**
 * Yield only frames bound to this POST. The user and assistant frames
 * carry no conversation ID, so bind them through the ordered commit chain.
 */
export async function* streamChat(
  options: StreamChatOptions,
): AsyncGenerator<ChatEvent> {
  const fetchImpl = options.fetchImpl ?? fetch;
  const timeoutMs = options.timeoutMs ?? DEFAULT_CHAT_TIMEOUT_MS;
  const deadlineAt = timeoutMs > 0 ? Date.now() + timeoutMs : null;

  const withTimeout = async <T>(promise: Promise<T>): Promise<T> => {
    if (deadlineAt === null) {
      return promise;
    }
    const remaining = deadlineAt - Date.now();
    if (remaining <= 0) {
      throw new ChatTimeoutError();
    }
    let timer: ReturnType<typeof setTimeout> | null = null;
    try {
      return await Promise.race([
        promise,
        new Promise<never>((_resolve, reject) => {
          timer = setTimeout(() => reject(new ChatTimeoutError()), remaining);
        }),
      ]);
    } finally {
      if (timer !== null) clearTimeout(timer);
    }
  };

  const response = await withTimeout(
    fetchImpl(
      `${CHAT_API_URL}/conversations/${options.conversationId}/messages`,
      {
        method: "POST",
        headers: authHeaders(options.token),
        body: JSON.stringify({
          client_message_id: options.clientMessageId,
          message: options.message,
          ...(options.productId ? { product_id: options.productId } : {}),
          ...(options.orderId ? { order_id: options.orderId } : {}),
          ...(options.confirmation ? { confirmation: options.confirmation } : {}),
        }),
        cache: "no-store",
        signal: options.signal,
      },
    ),
  );

  if (!response.ok) {
    throw new ChatApiError(response.status, await readError(response));
  }

  if (response.body === null) {
    throw new ChatApiError(0, "The answer stream is unavailable.");
  }

  const reader = response.body.getReader();
  const parser = new SseParser();
  let conversationSeen = false;
  let userId: string | null = null;
  let assistantId: string | null = null;
  let statusSeen = false;

  try {
    while (true) {
      const { done, value } = await withTimeout(reader.read());

      if (done) {
        break;
      }

      if (value === undefined) {
        continue;
      }

      for (const raw of parser.push(value)) {
        const event = parseChatEvent(raw);
        if (event === null) continue;

        switch (event.type) {
          case "conversation":
            if (conversationSeen || event.conversation.id !== options.conversationId) continue;
            conversationSeen = true;
            break;
          case "user_message":
            if (
              !conversationSeen || userId !== null ||
              event.message.client_message_id !== options.clientMessageId ||
              event.message.content !== options.message ||
              event.message.reply_to_message_id !== null
            ) continue;
            userId = event.message.id;
            break;
          case "status":
            if (userId === null || assistantId !== null || statusSeen) continue;
            statusSeen = true;
            break;
          case "assistant_message":
            if (
              userId === null || assistantId !== null || event.message.id === userId ||
              event.message.client_message_id !== null ||
              event.message.reply_to_message_id !== userId
            ) continue;
            assistantId = event.message.id;
            break;
          case "confirmation":
            if (
              assistantId === null ||
              event.confirmation.conversation_id !== options.conversationId
            ) continue;
            break;
          case "done":
            if (
              assistantId === null ||
              event.conversation_id !== options.conversationId ||
              event.user_message_id !== userId ||
              event.assistant_message_id !== assistantId
            ) continue;
            break;
          case "error":
            break;
        }
        yield event;
        if (event.type === "done" || event.type === "error") return;
      }
    }

    parser.end();
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
