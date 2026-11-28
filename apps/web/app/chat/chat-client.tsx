"use client";

import Link from "next/link";
import {
  useCallback,
  useEffect,
  useReducer,
  useRef,
  useState,
  type FormEvent,
} from "react";

import {
  ChatApiError,
  chatReducer,
  getMessages,
  initialChatState,
  listConversations,
  setFeedback,
  streamChat,
  type ChatMessage,
  type Conversation,
  type FeedbackRating,
} from "@/lib/chat";
import { createClient } from "@/lib/supabase/browser";
import { chatHref } from "@/lib/chat-location";
import { statusLabel, type OrderSummary } from "@/lib/commerce";
import { ticketIntent } from "@/lib/ticket-intent";
import { TicketEditor } from "../tickets/ticket-editor";

const PAGE_SIZE = 50;
const MAX_MESSAGE_CHARS = 3200;

function newId(): string {
  return crypto.randomUUID();
}

type PendingSend = {
  conversationId: string;
  optimistic: ChatMessage & { client_message_id: string };
};

type SelectedOrder = Pick<OrderSummary, "id" | "status">;
type TicketDraft = { subject: string; description: string; order: SelectedOrder | null };

export function ChatClient({ accountId, initialOrder, initialConversation, explicitWorkspace, notices }: {
  accountId: string;
  initialOrder: SelectedOrder | null;
  initialConversation: string | null;
  explicitWorkspace: boolean;
  notices: string[];
}) {
  const supabaseRef = useRef<ReturnType<typeof createClient> | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const sendingRef = useRef(false);
  const selectedIdRef = useRef(initialConversation);
  const initialHistory = useRef(initialConversation);
  const skipAutoSelection = useRef(explicitWorkspace);
  const orderRef = useRef(initialOrder);
  const historyRef = useRef<ChatMessage[]>([]);
  const userIdRef = useRef<string | null>(null);
  const customerVersion = useRef(0);
  const conversationVersion = useRef(0);
  const lastSend = useRef<PendingSend | null>(null);

  const [token, setToken] = useState<string | null>(null);
  const [userId, setUserId] = useState<string | null>(null);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [selectedId, setSelectedId] = useState(initialConversation);
  const [order, setOrder] = useState(initialOrder);
  const [workspaceNotices, setWorkspaceNotices] = useState(notices);
  const [historyTotal, setHistoryTotal] = useState(0);
  const [loadingHistory, setLoadingHistory] = useState(Boolean(initialConversation));
  const [feedbackError, setFeedbackError] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [ticketDraft, setTicketDraft] = useState<TicketDraft | null>(null);
  const [createdTicket, setCreatedTicket] = useState<string | null>(null);

  const [chat, dispatch] = useReducer(chatReducer, initialChatState);

  useEffect(() => {
    historyRef.current = chat.messages;
  }, [chat.messages]);

  const supabase = useCallback(() => {
    supabaseRef.current ??= createClient();
    return supabaseRef.current;
  }, []);

  const clearOrder = useCallback((conversationId: string | null) => {
    orderRef.current = null;
    setOrder(null);
    setWorkspaceNotices([]);
    window.history.replaceState(null, "", chatHref(null, conversationId));
  }, []);

  const invalidateConversationRequests = useCallback(() => {
    conversationVersion.current++;
    lastSend.current = null;
    abortRef.current?.abort();
    abortRef.current = null;
    sendingRef.current = false;
    historyRef.current = [];
  }, []);

  const leaveConversation = useCallback(() => {
    invalidateConversationRequests();
    initialHistory.current = null;
    skipAutoSelection.current = true;
    setDraft("");
    setTicketDraft(null);
    setCreatedTicket(null);
  }, [invalidateConversationRequests]);

  const invalidateCustomerRequests = useCallback(() => {
    customerVersion.current++;
    invalidateConversationRequests();
  }, [invalidateConversationRequests]);

  const resetCustomerState = useCallback(() => {
    customerVersion.current++;
    leaveConversation();
    selectedIdRef.current = null;
    orderRef.current = null;
    userIdRef.current = null;

    dispatch({ type: "reset" });
    setToken(null);
    setUserId(null);
    setConversations([]);
    setSelectedId(null);
    setOrder(null);
    setWorkspaceNotices([]);
    setHistoryTotal(0);
    setLoadingHistory(false);
    setDraft("");
    setFeedbackError(null);
    setLoadError(null);
  }, [leaveConversation]);

  const refreshConversations = useCallback(
    async (authToken: string) => {
      const version = customerVersion.current;
      try {
        const data = await listConversations(authToken);
        if (customerVersion.current === version) {
          setConversations(data.items);
        }
      } catch {
        // The list is a convenience; a failure must not clear the chat.
      }
    },
    [],
  );

  const loadMessages = useCallback(
    async (authToken: string, conversationId: string, append: boolean) => {
      const version = conversationVersion.current;
      setLoadingHistory(true);

      try {
        const offset = append
          ? historyRef.current.filter((message) => !message.optimistic)
              .length
          : 0;
        const data = await getMessages(authToken, conversationId, {
          limit: PAGE_SIZE,
          offset,
        });

        if (conversationVersion.current !== version) {
          return;
        }

        setHistoryTotal(data.total);
        dispatch({
          type: "history",
          conversationId,
          messages: data.items,
          append,
        });
      } catch (error) {
        if (conversationVersion.current === version) {
          setLoadError(
            error instanceof ChatApiError
              ? error.message
              : "The conversation history could not be loaded.",
          );
        }
      } finally {
        if (conversationVersion.current === version) {
          setLoadingHistory(false);
        }
      }
    },
    [],
  );

  const selectConversation = useCallback(
    (conversationId: string) => {
      if (selectedIdRef.current === conversationId) {
        return;
      }

      leaveConversation();
      clearOrder(conversationId);

      selectedIdRef.current = conversationId;
      setSelectedId(conversationId);
      setLoadingHistory(false);
      setHistoryTotal(0);
      setLoadError(null);
      setFeedbackError(null);
      dispatch({ type: "reset" });

      if (token) {
        void loadMessages(token, conversationId, false);
      }
    },
    [clearOrder, leaveConversation, loadMessages, token],
  );

  useEffect(() => {
    const client = supabase();
    let cancelled = false;

    const { data } = client.auth.onAuthStateChange((_event, session) => {
      if (cancelled) {
        return;
      }

      if (!session || session.user.id !== accountId) {
        resetCustomerState();
        return;
      }

      if (
        userIdRef.current !== null &&
        userIdRef.current !== session.user.id
      ) {
        resetCustomerState();
      }

      userIdRef.current = session.user.id;
      setUserId(session.user.id);
      setToken(session.access_token);
    });

    return () => {
      cancelled = true;
      invalidateCustomerRequests();
      data.subscription.unsubscribe();
    };
  }, [accountId, invalidateCustomerRequests, resetCustomerState, supabase]);

  useEffect(() => {
    if (!token) {
      return;
    }

    let cancelled = false;
    const version = customerVersion.current;
    const restoreId = initialHistory.current;
    if (restoreId) {
      initialHistory.current = null;
      void loadMessages(token, restoreId, false);
    }

    void listConversations(token)
      .then((data) => {
        if (cancelled || customerVersion.current !== version) {
          return;
        }

        setConversations(data.items);
        const first = data.items[0];

        if (first && selectedIdRef.current === null && !skipAutoSelection.current) {
          selectConversation(first.id);
        }
      })
      .catch(() => {
        if (!cancelled && customerVersion.current === version) {
          setLoadError("Conversations could not be loaded.");
        }
      });

    return () => {
      cancelled = true;
    };
  }, [loadMessages, selectConversation, token]);

  async function handleSend(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();

    const content = draft.trim();
    const byteLength = new TextEncoder().encode(content).length;

    if (!token || !content || sendingRef.current || loadingHistory || ticketDraft) {
      return;
    }

    if (byteLength > MAX_MESSAGE_CHARS) {
      setLoadError("Message is too long (3200 UTF-8 bytes maximum).");
      return;
    }

    setDraft("");
    const issue = ticketIntent(content);
    if (issue) {
      setCreatedTicket(null);
      setTicketDraft({ ...issue, order: orderRef.current });
      return;
    }

    const conversationId = selectedIdRef.current ?? newId();
    const clientMessageId = newId();

    const optimistic: PendingSend["optimistic"] = {
      id: `optimistic:${clientMessageId}`,
      role: "user",
      content,
      citations: [],
      created_at: new Date().toISOString(),
      feedback_rating: null,
      client_message_id: clientMessageId,
      reply_to_message_id: null,
      optimistic: true,
    };

    await sendMessage(token, { conversationId, optimistic });
  }

  async function sendMessage(
    authToken: string,
    attempt: PendingSend,
  ) {
    if (sendingRef.current || loadingHistory) {
      return;
    }

    const { conversationId, optimistic } = attempt;
    const requestId = newId();
    sendingRef.current = true;
    lastSend.current = attempt;
    setLoadError(null);
    setFeedbackError(null);
    dispatch({ type: "start", requestId, conversationId, optimistic });

    if (selectedIdRef.current === null) {
      selectedIdRef.current = conversationId;
      setSelectedId(conversationId);
    }

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      for await (const chatEvent of streamChat({
        token: authToken,
        conversationId,
        clientMessageId: optimistic.client_message_id,
        message: optimistic.content,
        signal: controller.signal,
      })) {
        if (abortRef.current !== controller) return;
        if (chatEvent.type === "conversation" && chatEvent.conversation.id === conversationId) {
          window.history.replaceState(null, "", chatHref(orderRef.current?.id ?? null, conversationId));
        }
        dispatch({ type: "event", requestId, event: chatEvent });
      }

      dispatch({ type: "eof", requestId });
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") {
        return;
      }

      dispatch({
        type: "fail",
        requestId,
        message:
          error instanceof ChatApiError
            ? error.message
            : "The message could not be sent. Please try again.",
      });
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
        sendingRef.current = false;
        void refreshConversations(authToken);
      }
    }
  }

  async function handleFeedback(messageId: string, rating: FeedbackRating) {
    if (!token) {
      return;
    }

    const version = conversationVersion.current;
    setFeedbackError(null);

    try {
      const result = await setFeedback(token, messageId, rating);
      if (conversationVersion.current !== version) {
        return;
      }
      dispatch({
        type: "feedback",
        messageId: result.message_id,
        rating: result.rating,
      });
    } catch (error) {
      if (conversationVersion.current !== version) {
        return;
      }
      setFeedbackError(
        error instanceof ChatApiError
          ? error.message
          : "Feedback could not be saved.",
      );
    }
  }

  function handleNewConversation() {
    leaveConversation();
    clearOrder(null);
    selectedIdRef.current = null;

    setSelectedId(null);
    setHistoryTotal(0);
    setLoadingHistory(false);
    setLoadError(null);
    setFeedbackError(null);
    dispatch({ type: "reset" });
  }

  const statusText = (() => {
    switch (chat.status) {
      case "sending":
        return "Sending your message…";
      case "streaming":
        return "The assistant is answering…";
      case "done":
        return "Answer complete.";
      case "error":
        return chat.error ?? "The answer could not be completed.";
      case "interrupted":
        return (
          chat.error ??
          "The connection ended before the answer completed."
        );
      default:
        return "";
    }
  })();

  return (
    <main className="min-h-screen bg-slate-950 text-slate-100">
      <div className="mx-auto flex min-h-screen max-w-6xl flex-col gap-4 p-4 lg:flex-row">
        <aside className="w-full shrink-0 rounded-2xl bg-slate-900 p-4 lg:w-72">
          <div className="flex items-center justify-between gap-2">
            <h1 className="text-lg font-semibold">Support chat</h1>
          </div>

          <button
            type="button"
            onClick={handleNewConversation}
            className="mt-4 w-full rounded-xl bg-indigo-500 px-3 py-2 text-sm font-medium text-white hover:bg-indigo-400"
          >
            New conversation
          </button>

          <nav aria-label="Conversations" className="mt-4 space-y-1">
            {conversations.map((conversation) => (
              <button
                key={conversation.id}
                type="button"
                onClick={() => selectConversation(conversation.id)}
                aria-current={
                  selectedId === conversation.id ? "true" : undefined
                }
                className={`block w-full truncate rounded-lg px-3 py-2 text-left text-sm ${
                  selectedId === conversation.id
                    ? "bg-slate-700 text-white"
                    : "text-slate-300 hover:bg-slate-800"
                }`}
              >
                {conversation.title || "Untitled conversation"}
              </button>
            ))}
          </nav>
        </aside>

        <section className="flex min-h-[70vh] flex-1 flex-col rounded-2xl bg-slate-900">
          <div className="flex items-center justify-between border-b border-slate-800 px-4 py-3">
            <p className="text-sm text-slate-300">
              {selectedId ? "Conversation" : "New conversation"}
            </p>
            <p className="text-xs text-slate-500" aria-hidden="true">
              {userId ? "Signed in" : ""}
            </p>
            <button type="button" disabled={!token || Boolean(ticketDraft)} className="text-sm underline disabled:opacity-50"
              onClick={() => {
                setCreatedTicket(null);
                setTicketDraft({ subject: "", description: "", order: orderRef.current });
              }}>Create ticket</button>
          </div>

          {workspaceNotices.length > 0 && (
            <div role="status" className="space-y-2 border-b border-slate-800 p-4">
              {workspaceNotices.map((notice) => <p key={notice}>{notice}</p>)}
              <button type="button" className="underline" onClick={() => clearOrder(selectedId)}>Clear selection</button>
            </div>
          )}
          {order && (
            <section aria-label="Selected order" className="space-y-2 border-b border-slate-800 p-4">
              <p className="break-all">
                <Link href={`/orders/${order.id}`} prefetch={false} className="underline">Order {order.id}</Link>
                {" · "}{statusLabel(order.status)}
              </p>
              <p className="text-sm text-slate-300">AI answers from the store knowledge base. It cannot inspect live orders, track shipments, or modify orders.</p>
              <button type="button" className="underline" onClick={() => clearOrder(selectedId)}>Clear order</button>
            </section>
          )}

          <div
            className="flex-1 space-y-4 overflow-y-auto p-4"
            aria-live="polite"
            aria-busy={chat.status === "sending" || chat.status === "streaming"}
          >
            {loadError && (
              <p role="alert" className="text-sm text-red-400">
                {loadError}
              </p>
            )}

            {chat.messages.length === 0 && !loadError && (
              <p className="text-sm text-slate-400">
                Ask about store policies such as returns and shipping. For live order details, open My orders.
              </p>
            )}

            {chat.messages.map((message) => (
              <article
                key={message.id}
                className={`max-w-[85%] rounded-2xl px-4 py-3 text-sm leading-6 ${
                  message.role === "user"
                    ? "ml-auto bg-indigo-500 text-white"
                    : "bg-slate-800 text-slate-100"
                }`}
              >
                <p className="whitespace-pre-wrap break-words">
                  {message.content}
                </p>

                {message.citations.length > 0 && (
                  <ol className="mt-2 list-decimal space-y-1 pl-5 text-xs text-slate-400">
                    {message.citations.map((citation) => (
                      <li key={`${message.id}:${citation.chunk_id}`}>
                        {citation.document_title}
                      </li>
                    ))}
                  </ol>
                )}

                {message.role === "assistant" && !message.optimistic && (
                  <div className="mt-2 flex items-center gap-2">
                    <button
                      type="button"
                      aria-label="Helpful answer"
                      aria-pressed={message.feedback_rating === 1}
                      onClick={() => handleFeedback(message.id, 1)}
                      className={`rounded-md px-2 py-1 text-xs ${
                        message.feedback_rating === 1
                          ? "bg-emerald-600 text-white"
                          : "bg-slate-700 text-slate-200 hover:bg-slate-600"
                      }`}
                    >
                      Helpful
                    </button>
                    <button
                      type="button"
                      aria-label="Unhelpful answer"
                      aria-pressed={message.feedback_rating === -1}
                      onClick={() => handleFeedback(message.id, -1)}
                      className={`rounded-md px-2 py-1 text-xs ${
                        message.feedback_rating === -1
                          ? "bg-rose-600 text-white"
                          : "bg-slate-700 text-slate-200 hover:bg-slate-600"
                      }`}
                    >
                      Not helpful
                    </button>
                  </div>
                )}
              </article>
            ))}

            {historyTotal > chat.messages.filter((m) => !m.optimistic).length &&
              selectedId && (
                <button
                  type="button"
                  onClick={() => {
                    if (token && selectedId) {
                      void loadMessages(token, selectedId, true);
                    }
                  }}
                  disabled={loadingHistory}
                  className="rounded-lg bg-slate-800 px-3 py-2 text-xs text-slate-200 hover:bg-slate-700 disabled:opacity-50"
                >
                  {loadingHistory ? "Loading…" : "Load older messages"}
                </button>
              )}
          </div>

          <div className="border-t border-slate-800 p-4">
            {ticketDraft && (
              <section aria-label="Ticket draft" className="mb-4 space-y-3 rounded-lg border border-slate-600 p-4">
                <h2 className="text-lg font-semibold">Review your support ticket</h2>
                <p className="text-sm">Edit the draft before confirming. It will not be submitted until you confirm.</p>
                <TicketEditor accountId={accountId} initialOrder={ticketDraft.order}
                  initialSubject={ticketDraft.subject} initialDescription={ticketDraft.description}
                  orderContextCleared={Boolean(ticketDraft.order && !order)}
                  confirmLabel="Confirm and create ticket"
                  onCancel={() => setTicketDraft(null)}
                  onSuccess={(ticket) => {
                    setCreatedTicket(ticket.id);
                    setTicketDraft(null);
                  }} />
              </section>
            )}
            {createdTicket && (
              <p role="status" className="mb-4 break-all">
                Ticket created.{" "}
                <Link href={`/tickets/${createdTicket}`} prefetch={false} className="underline">
                  View ticket {createdTicket}
                </Link>
              </p>
            )}
            <p
              role="status"
              className={`mb-2 min-h-5 text-xs ${
                chat.status === "error" || chat.status === "interrupted"
                  ? "text-rose-400"
                  : "text-slate-400"
              }`}
            >
              {statusText}
            </p>

            {!ticketDraft && (chat.status === "interrupted" || chat.status === "error") && (
              <button
                type="button"
                className="mb-2 rounded-md bg-slate-800 px-3 py-2 text-xs"
                onClick={() => {
                  if (token && lastSend.current) {
                    void sendMessage(token, lastSend.current);
                  }
                }}
              >
                Retry last message
              </button>
            )}

            {feedbackError && (
              <p role="alert" className="mb-2 text-xs text-rose-400">
                {feedbackError}
              </p>
            )}

            <form onSubmit={handleSend} className="flex items-end gap-2">
              <label htmlFor="chat-message" className="sr-only">
                Message
              </label>
              <textarea
                id="chat-message"
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                rows={2}
                maxLength={MAX_MESSAGE_CHARS}
                placeholder="Type your message…"
                disabled={Boolean(ticketDraft)}
                className="min-h-12 flex-1 resize-none rounded-xl bg-slate-800 px-3 py-2 text-sm text-slate-100 outline-none placeholder:text-slate-500 focus:ring-2 focus:ring-indigo-500"
              />
              <button
                type="submit"
                disabled={
                  !token ||
                  Boolean(ticketDraft) ||
                  loadingHistory ||
                  draft.trim().length === 0 ||
                  chat.status === "sending" ||
                  chat.status === "streaming"
                }
                className="h-12 rounded-xl bg-indigo-500 px-5 text-sm font-medium text-white hover:bg-indigo-400 disabled:cursor-not-allowed disabled:opacity-50"
              >
                Send
              </button>
            </form>
          </div>
        </section>
      </div>
    </main>
  );
}
