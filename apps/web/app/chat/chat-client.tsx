"use client";

import Link from "next/link";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useReducer,
  useRef,
  useState,
  type FormEvent,
} from "react";

import {
  ChatApiError,
  ChatTimeoutError,
  chatReducer,
  fetchConfirmations,
  getMessages,
  initialChatState,
  isRetryableHttpStatus,
  listConversations,
  reconcileInterruptedSend,
  setFeedback,
  streamChat,
  type ChatMessage,
  type ConfirmationActionPayload,
  type ConfirmationCard,
  type Conversation,
  type FeedbackRating,
} from "@/lib/chat";
import { ConfirmationCardView } from "./confirmation-card";
import { shouldSubmitOnComposerKeyDown } from "./composer-keys";
import { createClient } from "@/lib/supabase/browser";
import { chatHref } from "@/lib/chat-location";
import { statusLabel, type OrderSummary } from "@/lib/commerce";
import { TicketEditor } from "../tickets/ticket-editor";

const PAGE_SIZE = 50;
const MAX_MESSAGE_CHARS = 3200;
const suggestions = ["What is the return policy?", "How do I cancel an order?", "Show me my orders."];
const messageTime = new Intl.DateTimeFormat("en", {
  dateStyle: "medium", timeStyle: "short", timeZone: "UTC",
});

function newId(): string {
  return crypto.randomUUID();
}

type PendingSend = {
  conversationId: string;
  optimistic: ChatMessage & { client_message_id: string };
  confirmation?: ConfirmationActionPayload;
};

type SelectedOrder = Pick<OrderSummary, "id" | "status">;
type SelectedProduct = { id: string; name: string; sku: string };
type TicketDraft = { subject: string; description: string; order: SelectedOrder | null };

export function ChatClient({ accountId, initialOrder, initialProduct = null, initialConversation, explicitWorkspace, notices }: {
  accountId: string;
  initialOrder: SelectedOrder | null;
  initialProduct?: SelectedProduct | null;
  initialConversation: string | null;
  explicitWorkspace: boolean;
  notices: string[];
}) {
  const supabaseRef = useRef<ReturnType<typeof createClient> | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const cancelRequestedRef = useRef(false);
  const activeRequestIdRef = useRef<string | null>(null);
  const sendingRef = useRef(false);
  const reconcilingRef = useRef(false);
  const selectedIdRef = useRef(initialConversation);
  const savedConversationRef = useRef(initialConversation);
  const initialHistory = useRef(initialConversation);
  const skipAutoSelection = useRef(explicitWorkspace);
  const orderRef = useRef<SelectedOrder | null>(initialOrder);
  const productRef = useRef<SelectedProduct | null>(initialProduct);
  const historyRef = useRef<ChatMessage[]>([]);
  const userIdRef = useRef<string | null>(null);
  const customerVersion = useRef(0);
  const conversationVersion = useRef(0);
  const listVersion = useRef(0);
  const loadingHistoryRef = useRef(false);
  const isComposingRef = useRef(false);
  const lastSend = useRef<PendingSend | null>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const transcriptRef = useRef<HTMLDivElement>(null);
  const followLatest = useRef(true);
  const historyAnchor = useRef<{ element: HTMLElement; top: number } | null>(null);

  const [token, setToken] = useState<string | null>(null);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [selectedId, setSelectedId] = useState(initialConversation);
  const [order, setOrder] = useState(initialOrder);
  const [product, setProduct] = useState(initialProduct);
  const [workspaceNotices, setWorkspaceNotices] = useState(notices);
  const [historyTotal, setHistoryTotal] = useState(0);
  const [loadingHistory, setLoadingHistory] = useState(Boolean(initialConversation));
  const [feedbackError, setFeedbackError] = useState<string | null>(null);
  const [pendingFeedbackIds, setPendingFeedbackIds] = useState<Record<string, boolean>>({});
  const [loadError, setLoadError] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [ticketDraft, setTicketDraft] = useState<TicketDraft | null>(null);
  const [createdTicket, setCreatedTicket] = useState<string | null>(null);
  const [confirmations, setConfirmations] = useState<ConfirmationCard[]>([]);
  const [submittingConfirmationId, setSubmittingConfirmationId] = useState<string | null>(null);
  const [uncertainConfirmationId, setUncertainConfirmationId] = useState<string | null>(null);

  const [chat, dispatch] = useReducer(chatReducer, initialChatState);

  useEffect(() => {
    historyRef.current = chat.messages;
  }, [chat.messages]);

  useLayoutEffect(() => {
    const transcript = transcriptRef.current;
    if (!transcript) return;
    const anchor = historyAnchor.current;
    historyAnchor.current = null;
    if (anchor?.element.isConnected) {
      transcript.scrollTop += anchor.element.getBoundingClientRect().top - transcript.getBoundingClientRect().top - anchor.top;
    } else if (followLatest.current) {
      transcript.scrollTop = transcript.scrollHeight;
    }
  }, [chat.messages]);

  const supabase = useCallback(() => {
    supabaseRef.current ??= createClient();
    return supabaseRef.current;
  }, []);

  const clearOrder = useCallback(() => {
    orderRef.current = null;
    setOrder(null);
    setWorkspaceNotices([]);
    window.history.replaceState(null, "", chatHref(null, savedConversationRef.current, productRef.current?.id ?? null));
  }, []);

  const clearProduct = useCallback(() => {
    productRef.current = null;
    setProduct(null);
    setWorkspaceNotices([]);
    window.history.replaceState(null, "", chatHref(orderRef.current?.id ?? null, savedConversationRef.current, null));
  }, []);

  const invalidateConversationRequests = useCallback(() => {
    conversationVersion.current++;
    lastSend.current = null;
    cancelRequestedRef.current = false;
    activeRequestIdRef.current = null;
    abortRef.current?.abort();
    abortRef.current = null;
    sendingRef.current = false;
    reconcilingRef.current = false;
    loadingHistoryRef.current = false;
    historyRef.current = [];
    historyAnchor.current = null;
    followLatest.current = true;
  }, []);

  const leaveConversation = useCallback(() => {
    invalidateConversationRequests();
    initialHistory.current = null;
    skipAutoSelection.current = true;
    setDraft("");
    setTicketDraft(null);
    setCreatedTicket(null);
    setConfirmations([]);
    setSubmittingConfirmationId(null);
    setUncertainConfirmationId(null);
  }, [invalidateConversationRequests]);

  const invalidateCustomerRequests = useCallback(() => {
    customerVersion.current++;
    invalidateConversationRequests();
  }, [invalidateConversationRequests]);

  const resetCustomerState = useCallback(() => {
    customerVersion.current++;
    leaveConversation();
    selectedIdRef.current = null;
    savedConversationRef.current = null;
    orderRef.current = null;
    userIdRef.current = null;

    dispatch({ type: "reset" });
    setToken(null);
    setConversations([]);
    setSelectedId(null);
    setOrder(null);
    productRef.current = null;
    setProduct(null);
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
      const request = ++listVersion.current;
      try {
        const data = await listConversations(authToken);
        if (customerVersion.current === version && listVersion.current === request) {
          setConversations(data.items);
        }
      } catch {
        // The list is a convenience; a failure must not clear the chat.
      }
    },
    [],
  );

  const refreshConfirmations = useCallback(
    async (authToken: string, conversationId: string) => {
      const version = conversationVersion.current;
      try {
        const cards = await fetchConfirmations(authToken, conversationId);
        if (conversationVersion.current === version && selectedIdRef.current === conversationId) {
          setConfirmations(cards);
        }
      } catch {
        // Keep existing state if confirmation fetch fails transiently.
      }
    },
    [],
  );

  const loadMessages = useCallback(
    async (authToken: string, conversationId: string, append: boolean) => {
      if (selectedIdRef.current !== conversationId || loadingHistoryRef.current || sendingRef.current) return;
      const version = conversationVersion.current;
      loadingHistoryRef.current = true;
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

        const transcript = transcriptRef.current;
        const element = append ? transcript?.querySelector("article") : null;
        if (transcript && element) {
          historyAnchor.current = { element, top: element.getBoundingClientRect().top - transcript.getBoundingClientRect().top };
        }
        setHistoryTotal(data.total);
        dispatch({
          type: "history",
          conversationId,
          messages: data.items,
          append,
        });
        if (!append) {
          void refreshConfirmations(authToken, conversationId);
        }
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
          loadingHistoryRef.current = false;
          setLoadingHistory(false);
        }
      }
    },
    [refreshConfirmations],
  );

  const selectConversation = useCallback(
    (conversationId: string) => {
      if (selectedIdRef.current === conversationId) {
        return;
      }

      leaveConversation();
      selectedIdRef.current = conversationId;
      savedConversationRef.current = conversationId;
      clearOrder();
      clearProduct();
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
    [clearOrder, clearProduct, leaveConversation, loadMessages, token],
  );

  useLayoutEffect(() => invalidateCustomerRequests, [accountId, invalidateCustomerRequests]);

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
      setToken(session.access_token);
    });

    return () => {
      cancelled = true;
      data.subscription.unsubscribe();
    };
  }, [accountId, resetCustomerState, supabase]);

  useEffect(() => {
    if (!token) {
      return;
    }

    let cancelled = false;
    const version = customerVersion.current;
    const request = ++listVersion.current;
    const restoreId = initialHistory.current;
    if (restoreId) {
      initialHistory.current = null;
      void loadMessages(token, restoreId, false);
    }

    void listConversations(token)
      .then((data) => {
        if (cancelled || customerVersion.current !== version || listVersion.current !== request) {
          return;
        }

        setConversations(data.items);
        const first = data.items[0];

        if (first && selectedIdRef.current === null && !skipAutoSelection.current) {
          selectConversation(first.id);
        }
      })
      .catch(() => {
        if (!cancelled && customerVersion.current === version && listVersion.current === request) {
          setLoadError("Conversations could not be loaded.");
        }
      });

    return () => {
      cancelled = true;
    };
  }, [loadMessages, selectConversation, token]);

  async function submitDraft() {
    const content = draft.trim();
    const byteLength = new TextEncoder().encode(content).length;

    if (
      !token ||
      !content ||
      sendingRef.current ||
      loadingHistory ||
      loadingHistoryRef.current ||
      ticketDraft ||
      awaitingAnswer
    ) {
      return;
    }

    if (byteLength > MAX_MESSAGE_CHARS) {
      setLoadError("Message is too long (3200 UTF-8 bytes maximum).");
      return;
    }

    setDraft("");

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

  async function handleSend(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await submitDraft();
  }

  async function sendMessage(
    authToken: string,
    attempt: PendingSend,
  ) {
    const { conversationId, optimistic } = attempt;
    if (
      sendingRef.current || loadingHistory || loadingHistoryRef.current ||
      (selectedIdRef.current !== null && selectedIdRef.current !== conversationId)
    ) {
      return;
    }

    const requestId = newId();
    activeRequestIdRef.current = requestId;
    cancelRequestedRef.current = false;
    sendingRef.current = true;
    followLatest.current = true;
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
    const isCurrent = () => abortRef.current === controller && selectedIdRef.current === conversationId;

    try {
      for await (const chatEvent of streamChat({
        token: authToken,
        conversationId,
        clientMessageId: optimistic.client_message_id,
        message: optimistic.content,
        productId: productRef.current?.id ?? null,
        orderId: orderRef.current?.id ?? null,
        confirmation: attempt.confirmation,
        signal: controller.signal,
      })) {
        if (!isCurrent()) return;
        if (chatEvent.type === "confirmation") {
          const incoming = chatEvent.confirmation;
          setConfirmations((prev) => {
            const updated = prev.map((c) => {
              if (c.id === incoming.id) return incoming;
              if (incoming.status === "pending" && c.status === "pending") {
                return { ...c, status: "superseded" as const };
              }
              return c;
            });
            return updated.some((c) => c.id === incoming.id) ? updated : [...updated, incoming];
          });
          continue;
        }
        if (chatEvent.type === "user_message" && savedConversationRef.current !== conversationId) {
          savedConversationRef.current = conversationId;
          window.history.replaceState(null, "", chatHref(
            orderRef.current?.id ?? null, conversationId, productRef.current?.id ?? null,
          ));
        }
        dispatch({ type: "event", requestId, event: chatEvent });
      }

      if (isCurrent()) dispatch({ type: "eof", requestId });
    } catch (error) {
      if (!isCurrent()) {
        return;
      }

      if (controller.signal.aborted) {
        if (cancelRequestedRef.current) {
          dispatch({ type: "cancel", requestId });
        }
        return;
      }

      if (error instanceof ChatTimeoutError) {
        dispatch({
          type: "fail",
          requestId,
          message: error.message,
          code: "client_timeout",
          retryable: true,
        });
        return;
      }

      dispatch({
        type: "fail",
        requestId,
        message:
          error instanceof ChatApiError
            ? error.message
            : "The message could not be sent. Please try again.",
        code: error instanceof ChatApiError ? `http_${error.status}` : "network_error",
        retryable: error instanceof ChatApiError ? isRetryableHttpStatus(error.status) : true,
      });
    } finally {
      if (isCurrent()) {
        abortRef.current = null;
        activeRequestIdRef.current = null;
        cancelRequestedRef.current = false;
        sendingRef.current = false;
        reconcilingRef.current = false;
        if (attempt.confirmation) {
          setSubmittingConfirmationId(null);
          setUncertainConfirmationId(attempt.confirmation.confirmation_id);
          void refreshConfirmations(authToken, conversationId).finally(() => {
            setUncertainConfirmationId((cur) => (cur === attempt.confirmation?.confirmation_id ? null : cur));
          });
        }
        void refreshConversations(authToken);
      }
    }
  }

  function handleCancelActive() {
    if (!abortRef.current || !activeRequestIdRef.current) {
      return;
    }
    cancelRequestedRef.current = true;
    abortRef.current.abort();
  }

  async function handleConfirmationDecision(card: ConfirmationCard, decision: "confirm" | "cancel") {
    if (!token || sendingRef.current || loadingHistory || loadingHistoryRef.current || submittingConfirmationId) {
      return;
    }
    const conversationId = selectedIdRef.current ?? card.conversation_id;
    const clientMessageId = newId();
    const label = decision === "confirm" ? "Confirm" : "Cancel";
    setSubmittingConfirmationId(card.id);
    setUncertainConfirmationId(null);
    const optimistic: PendingSend["optimistic"] = {
      id: `optimistic:${clientMessageId}`,
      role: "user",
      content: label,
      citations: [],
      created_at: new Date().toISOString(),
      feedback_rating: null,
      client_message_id: clientMessageId,
      reply_to_message_id: null,
      optimistic: true,
    };
    await sendMessage(token, {
      conversationId,
      optimistic,
      confirmation: {
        confirmation_id: card.id,
        decision,
        operation_type: card.operation_type,
        target_resource_id: card.target_resource_id,
        parameters: card.parameters,
      },
    });
  }

  async function retryMessage(authToken: string, attempt: PendingSend) {
    if (sendingRef.current || reconcilingRef.current || loadingHistory || loadingHistoryRef.current) {
      return;
    }

    const shouldReconcile =
      !attempt.optimistic.optimistic ||
      chat.status === "interrupted" ||
      chat.errorCode === "generation_timeout" ||
      chat.errorCode === "client_timeout" ||
      chat.errorCode === "network_error";

    const version = conversationVersion.current;
    const requestIdAtStart = chat.activeRequestId;
    reconcilingRef.current = true;
    let outcome: "reconciled" | "retry" | "aborted" = "retry";
    try {
      outcome = await reconcileInterruptedSend({
        token: authToken,
        conversationId: attempt.conversationId,
        requestId: requestIdAtStart,
        clientMessageId: attempt.optimistic.client_message_id,
        userMessageId: attempt.optimistic.id,
        shouldReconcile,
        pageSize: PAGE_SIZE,
        fetchMessages: getMessages,
        isCurrent: () =>
          conversationVersion.current === version &&
          selectedIdRef.current === attempt.conversationId &&
          activeRequestIdRef.current === null,
        dispatch,
      });
    } finally {
      reconcilingRef.current = false;
    }

    if (outcome !== "retry") {
      return;
    }

    await sendMessage(authToken, attempt);
  }

  async function handleFeedback(messageId: string, rating: FeedbackRating) {
    if (!token || pendingFeedbackIds[messageId]) {
      return;
    }

    const version = conversationVersion.current;
    setFeedbackError(null);
    setPendingFeedbackIds((prev) => ({ ...prev, [messageId]: true }));

    try {
      const result = await setFeedback(token, messageId, rating);
      if (conversationVersion.current !== version || result.message_id !== messageId) {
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
    } finally {
      setPendingFeedbackIds((prev) => {
        if (!prev[messageId]) return prev;
        const next = { ...prev };
        delete next[messageId];
        return next;
      });
    }
  }

  function handleNewConversation() {
    leaveConversation();
    selectedIdRef.current = null;
    savedConversationRef.current = null;
    clearOrder();
    clearProduct();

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
      case "cancelled":
        return chat.error ?? "Request cancelled.";
      default:
        return "";
    }
  })();

  const awaitingAnswer = chat.status === "sending" || chat.status === "streaming";
  const hasOlderMessages = historyTotal > chat.messages.filter((message) => !message.optimistic).length;
  const repliedUserIds = new Set(
    chat.messages
      .filter((m) => m.role === "assistant" && m.reply_to_message_id !== null)
      .map((m) => m.reply_to_message_id as string),
  );
  const lastUserMessage = [...chat.messages].reverse().find((m) => m.role === "user");
  const hasAffectedUserMessage =
    (chat.status === "error" || chat.status === "interrupted" || chat.status === "cancelled") &&
    chat.messages.some(
      (message) =>
        message.role === "user" &&
        ((chat.failedClientMessageId !== null &&
          message.client_message_id === chat.failedClientMessageId) ||
          (chat.failedClientMessageId === null && lastUserMessage?.id === message.id)),
    );
  return (
    <main className="sp-main">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1>Support chat</h1>
          <p className="sp-muted mt-1 text-sm">Ask the AI assistant about store policies, orders, or support.</p>
        </div>
        <div className="sp-actions">
          <button type="button" className="sp-button" disabled={!token || Boolean(ticketDraft)}
            onClick={() => {
              setCreatedTicket(null);
              setTicketDraft({ subject: "", description: "", order: orderRef.current });
            }}>Create ticket</button>
          <button type="button" className="sp-primary" onClick={handleNewConversation}>New conversation</button>
        </div>
      </header>
      <div className="sp-card grid items-stretch !p-0 md:grid-cols-[minmax(0,1fr)_minmax(0,3fr)]">
        <aside className="min-w-0 space-y-2 border-b border-[var(--line)] bg-[var(--canvas)] p-3 md:rounded-l-xl md:border-r md:border-b-0" aria-labelledby="chat-history">
          <h2 id="chat-history" className="text-sm font-semibold">Conversation history</h2>
          {conversations.length ? (
            <nav aria-label="Conversations" className="flex max-h-24 flex-wrap gap-1 overflow-y-auto p-1 md:max-h-[65dvh] md:flex-col md:flex-nowrap">
              {conversations.map((conversation) => (
                <button key={conversation.id} type="button" onClick={() => selectConversation(conversation.id)}
                  aria-current={selectedId === conversation.id ? "true" : undefined}
                  className={`min-w-0 max-w-full shrink-0 truncate rounded-lg px-2 py-2 text-left text-sm ${
                    selectedId === conversation.id
                      ? "bg-[var(--surface)] font-semibold text-[var(--accent)]"
                      : "sp-muted hover:bg-[var(--surface)]"
                  }`}>
                  {conversation.title || "Untitled conversation"}
                </button>
              ))}
            </nav>
          ) : <p className="sp-muted text-xs">Your recent conversations will appear here.</p>}
        </aside>

        <section className="min-w-0" aria-label="Support assistant">
          <div className="border-b border-[var(--line)] px-4 py-3 text-sm font-semibold [overflow-wrap:anywhere]">
            {selectedId ? conversations.find(({ id }) => id === selectedId)?.title || "Conversation" : "New conversation"}
          </div>

          {workspaceNotices.length > 0 && (
            <div role="status" className="space-y-2 border-b border-[var(--line)] p-4 text-sm">
              {workspaceNotices.map((notice) => <p key={notice}>{notice}</p>)}
              <button type="button" className="sp-button" onClick={() => { clearOrder(); clearProduct(); }}>Clear selection</button>
            </div>
          )}
          {order && (
            <section aria-label="Selected order" className="space-y-2 border-b border-[var(--line)] p-4 text-sm">
              <div className="sp-actions justify-between">
                <div className="sp-actions min-w-0">
                  <Link href={`/orders/${order.id}`} prefetch={false} className="font-medium text-[var(--accent)] [overflow-wrap:anywhere] hover:underline">Order {order.id}</Link>
                  <span className="sp-badge" data-status={order.status}>{statusLabel(order.status)}</span>
                </div>
                <button type="button" className="sp-button" onClick={clearOrder}>Clear order</button>
              </div>
              <p className="sp-muted">ShopPilot AI can help you explore products, check orders, understand store policies, request cancellations and returns, check refund status, and create support tickets. Actions that change your orders require confirmation. Payments must be completed through the order page. Real-time shipment tracking is not available.</p>
            </section>
          )}
          {product && (
            <section aria-label="Selected product" className="space-y-2 border-b border-[var(--line)] p-4 text-sm">
              <div className="sp-actions justify-between">
                <div className="sp-actions min-w-0">
                  <Link href={`/products/${product.id}`} prefetch={false} className="font-medium text-[var(--accent)] [overflow-wrap:anywhere] hover:underline">{product.name}</Link>
                  <span className="sp-badge">SKU: {product.sku}</span>
                </div>
                <button type="button" className="sp-button" onClick={clearProduct}>Clear product</button>
              </div>
              <p className="sp-muted">Questions about stock, price, or details will use this product automatically unless you ask about another item.</p>
            </section>
          )}

          <div ref={transcriptRef} className="h-[clamp(15rem,48dvh,42rem)] space-y-4 overflow-y-auto p-4 [overflow-anchor:none]"
            role="region" aria-label="Chat messages" aria-live="polite" aria-busy={awaitingAnswer} tabIndex={0}
            onScroll={(event) => {
              const { scrollHeight, clientHeight, scrollTop } = event.currentTarget;
              followLatest.current = scrollHeight - clientHeight - scrollTop < 32;
            }}>
            {loadError && <p role="alert" className="text-sm text-red-800">{loadError}</p>}
            {loadingHistory && chat.messages.length === 0 && <p role="status" className="sp-muted text-sm">Loading messages…</p>}
            {chat.messages.length === 0 && !loadError && !loadingHistory && (
              <div className="mx-auto grid max-w-md justify-items-center gap-2 py-8 text-center sm:py-12">
                <span aria-hidden="true" className="grid size-11 place-items-center rounded-xl bg-[var(--accent)] text-sm font-semibold text-white">AI</span>
                <h2 className="text-lg font-semibold">How can I help?</h2>
                <p className="sp-muted text-sm">Explore products, check orders, understand store policies, request cancellations and returns, check refund status, or create a support ticket. Actions that change your orders require confirmation; payments are completed on the order page.</p>
              </div>
            )}
            {hasOlderMessages && selectedId && (
              <button type="button" onClick={() => {
                if (token && !sendingRef.current) void loadMessages(token, selectedId, true);
              }} disabled={loadingHistory || awaitingAnswer} className="sp-button">
                {loadingHistory ? "Loading…" : "Load older messages"}
              </button>
            )}

            {chat.messages.map((message) => {
              const createdAt = Date.parse(message.created_at);
              const isAffectedInSession =
                message.role === "user" &&
                (chat.status === "error" || chat.status === "interrupted" || chat.status === "cancelled") &&
                ((chat.failedClientMessageId !== null &&
                  message.client_message_id === chat.failedClientMessageId) ||
                  (chat.failedClientMessageId === null && lastUserMessage?.id === message.id));
              const isUnansweredPersisted =
                message.role === "user" &&
                !message.optimistic &&
                !repliedUserIds.has(message.id) &&
                !(awaitingAnswer && lastUserMessage?.id === message.id) &&
                !isAffectedInSession;
              const messageError = isAffectedInSession
                ? chat.error
                : isUnansweredPersisted
                  ? "No assistant response was saved for this message."
                  : null;
              const canRetryMessage =
                Boolean(token) &&
                !awaitingAnswer &&
                !ticketDraft &&
                message.client_message_id !== null &&
                ((isAffectedInSession && chat.errorRetryable) || isUnansweredPersisted);
              return (
                <article key={message.id}
                  className={`w-fit max-w-[min(92%,43rem)] rounded-xl border border-[var(--line)] px-3 py-2 text-sm ${
                    message.role === "user" ? "ml-auto bg-[var(--canvas)]" : "bg-[var(--surface)]"
                  }`}>
                  <div className="sp-muted mb-1 flex flex-wrap items-baseline gap-x-2 text-xs">
                    <p className="font-semibold text-[var(--accent)]">{message.role === "assistant" ? "ShopPilot AI" : "You"}</p>
                    {!message.optimistic && Number.isFinite(createdAt) &&
                      <time dateTime={message.created_at}>{messageTime.format(createdAt)} UTC</time>}
                  </div>
                  <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{message.content}</p>
                  {messageError && (
                    <div role="alert" className="mt-2 flex flex-wrap items-center gap-2 border-t border-[var(--line)] pt-2 text-xs text-red-800">
                      <span>{messageError}</span>
                      {canRetryMessage && token && selectedId && message.client_message_id && (
                        <button
                          type="button"
                          className="sp-button !text-xs"
                          onClick={() => {
                            void retryMessage(token, {
                              conversationId: selectedId,
                              optimistic: {
                                ...message,
                                client_message_id: message.client_message_id as string,
                              },
                            });
                          }}
                        >
                          Retry
                        </button>
                      )}
                    </div>
                  )}
                  {message.citations.length > 0 && (
                    <div className="mt-2 space-y-1 border-t border-[var(--line)] pt-2 text-xs">
                      <p className="font-semibold">Sources</p>
                      <ol className="sp-muted list-decimal space-y-1 pl-4 [overflow-wrap:anywhere]">
                        {message.citations.map((citation) => (
                          <li key={`${citation.chunk_id}-${citation.number}`} value={citation.number}>
                            {citation.document_title}
                          </li>
                        ))}
                      </ol>
                    </div>
                  )}
                  {message.role === "assistant" && !message.optimistic && (
                    <div className="sp-actions mt-2">
                      <button type="button" aria-label="Helpful answer" aria-pressed={message.feedback_rating === 1}
                        disabled={Boolean(pendingFeedbackIds[message.id])}
                        onClick={() => handleFeedback(message.id, 1)}
                        className="sp-button !text-xs aria-pressed:border-[var(--accent)] aria-pressed:text-[var(--accent)]">Helpful</button>
                      <button type="button" aria-label="Unhelpful answer" aria-pressed={message.feedback_rating === -1}
                        disabled={Boolean(pendingFeedbackIds[message.id])}
                        onClick={() => handleFeedback(message.id, -1)}
                        className="sp-button !text-xs aria-pressed:border-[var(--accent)] aria-pressed:text-[var(--accent)]">Not helpful</button>
                    </div>
                  )}
                  {message.role === "assistant" &&
                    !message.optimistic &&
                    confirmations
                      .filter(
                        (card) =>
                          card.user_message_id === message.reply_to_message_id ||
                          (card.response_message_id !== null &&
                            card.response_message_id === message.reply_to_message_id),
                      )
                      .map((card) => (
                        <ConfirmationCardView
                          key={`${card.id}:${message.id}`}
                          card={card}
                          submitting={submittingConfirmationId === card.id}
                          uncertain={uncertainConfirmationId === card.id}
                          onDecision={handleConfirmationDecision}
                        />
                      ))}
                </article>
              );
            })}
          </div>

          <div className="space-y-3 border-t border-[var(--line)] p-4">
            {ticketDraft && (
              <section aria-label="Ticket draft" className="sp-card space-y-3">
                <h2 className="text-lg font-semibold">Review your support ticket</h2>
                <p className="sp-muted text-sm">Edit the draft before confirming. It will not be submitted until you confirm.</p>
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
              <p role="status" className="rounded-lg border border-[var(--line)] bg-[var(--canvas)] p-3 text-sm [overflow-wrap:anywhere]">
                Ticket created.{" "}
                <Link href={`/tickets/${createdTicket}`} prefetch={false} className="font-semibold text-[var(--accent)] hover:underline">
                  View ticket {createdTicket}
                </Link>
              </p>
            )}
            {(!hasAffectedUserMessage && statusText) && (
              <p role="status" className={`text-xs ${
                chat.status === "error" || chat.status === "interrupted" || chat.status === "cancelled" ? "text-red-800" : "sp-muted"
              }`}>
                {statusText}
              </p>
            )}

            {awaitingAnswer && (
              <button
                type="button"
                className="sp-button"
                onClick={handleCancelActive}
              >
                Cancel
              </button>
            )}

            {!hasAffectedUserMessage && !ticketDraft && (chat.status === "interrupted" || chat.status === "cancelled" || (chat.status === "error" && chat.errorRetryable)) && (
              <button
                type="button"
                className="sp-button"
                onClick={() => {
                  if (token && lastSend.current) {
                    void retryMessage(token, lastSend.current);
                  }
                }}
              >
                Retry last message
              </button>
            )}

            {feedbackError && (
              <p role="alert" className="text-xs text-red-800">
                {feedbackError}
              </p>
            )}

            {!ticketDraft && !loadingHistory && !awaitingAnswer && (
              <div className="sp-actions" role="group" aria-label="Suggested questions">
                {suggestions.map((suggestion) => (
                  <button type="button" key={suggestion} className="sp-button !text-xs" onClick={() => {
                    setDraft(suggestion);
                    composerRef.current?.focus();
                  }}>{suggestion}</button>
                ))}
              </div>
            )}
            <form onSubmit={handleSend} className="flex items-end gap-2">
              <label htmlFor="chat-message" className="sr-only">
                Message
              </label>
              <textarea
                id="chat-message"
                ref={composerRef}
                value={draft}
                onChange={(event) => setDraft(event.target.value)}
                onCompositionStart={() => {
                  isComposingRef.current = true;
                }}
                onCompositionEnd={() => {
                  isComposingRef.current = false;
                }}
                onKeyDown={(event) => {
                  if (
                    event.key === "Enter" &&
                    !event.shiftKey &&
                    !event.nativeEvent.isComposing &&
                    !isComposingRef.current &&
                    event.keyCode !== 229
                  ) {
                    event.preventDefault();
                    if (
                      shouldSubmitOnComposerKeyDown({
                        key: event.key,
                        shiftKey: event.shiftKey,
                        isComposing: event.nativeEvent.isComposing || isComposingRef.current,
                        keyCode: event.keyCode,
                        draft,
                        canSubmit: Boolean(token) && !ticketDraft && !loadingHistory && !awaitingAnswer,
                      })
                    ) {
                      void submitDraft();
                    }
                  }
                }}
                rows={2}
                maxLength={MAX_MESSAGE_CHARS}
                placeholder="Type your message…"
                disabled={Boolean(ticketDraft)}
                className="sp-input min-w-0 flex-1 resize-y"
              />
              <button
                type="submit"
                disabled={
                  !token ||
                  Boolean(ticketDraft) ||
                  loadingHistory ||
                  draft.trim().length === 0 ||
                  awaitingAnswer
                }
                className="sp-primary"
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
