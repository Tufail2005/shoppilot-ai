import { ApiError, authenticatedJson } from "./api";

export type Page<T> = { items: T[]; total: number; limit: number; offset: number };
export const PAGE_SIZE = 20;

export type OrderSummary = {
  id: string;
  customer_id: string;
  status: string;
  total: string;
  currency?: string;
  created_at: string;
  expires_at?: string | null;
  item_summary?: { line_count: number; first_product_name: string | null };
  customer_label?: { display_name: string | null };
};

export type OrderDetail = OrderSummary & {
  items: {
    id: string;
    product_id: string;
    product_name: string;
    product_sku: string;
    quantity: number;
    price: string;
    line_total: string;
  }[];
};

export type TicketStatus = "open" | "in_progress" | "waiting_customer" | "escalated" | "resolved" | "closed";
export type TicketPriority = "low" | "medium" | "high" | "urgent";
export type Ticket = {
  id: string;
  customer_id: string;
  order_id: string | null;
  subject: string;
  description: string | null;
  status: TicketStatus;
  priority: TicketPriority;
  assigned_to_type: "ai" | "admin";
  assigned_admin_id: string | null;
  created_at: string;
  updated_at: string;
  customer_label?: { display_name: string | null };
};
export type TicketMessage = {
  id: string;
  sender_type: "customer" | "ai" | "admin";
  content: string;
  created_at: string;
  citations?: { document_id: string; chunk_id: string; document_title: string }[] | null;
};

export type TicketProcessing = {
  state: "idle" | "queued" | "processing" | "paused";
  clarification_id: string | null;
  reply_kind: "details" | "order" | "refund_confirmation" | null;
  human_clarification: { id: string; content: string } | null;
};

export type TicketReply = {
  client_message_id: string;
  in_reply_to_message_id: string;
  content: string;
  order_id: string | null;
  confirm_whole_refund: boolean;
};

export function getTicketProcessing(token: string, id: string, signal?: AbortSignal) {
  return authenticatedJson<TicketProcessing>(`/tickets/${id}/processing`, token, { signal },
    typeof window !== "undefined");
}

export function submitTicketReply(token: string, id: string, reply: TicketReply, signal: AbortSignal) {
  return authenticatedJson<TicketMessage>(`/tickets/${id}/messages`, token, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(reply), signal,
  }, true);
}

export function uuidParam(value: unknown): string | null {
  return typeof value === "string" && value.length === 36 &&
    /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(value)
    ? value.toLowerCase()
    : null;
}

export function parseOffset(value: string | string[] | undefined): number {
  if (typeof value !== "string" || !/^(0|[1-9]\d*)$/.test(value) || value.trim() !== value) return 0;
  const offset = Number(value);
  return Number.isSafeInteger(offset) && offset <= 2_147_483_647 &&
    offset % PAGE_SIZE === 0 ? offset : 0;
}

type Params = Record<string, string | string[] | undefined>;
export const orderStatuses = ["pending", "confirmed", "processing", "shipped", "delivered", "cancelled", "refunded"] as const;
export const ticketStatuses = ["open", "in_progress", "waiting_customer", "escalated", "resolved", "closed"] as const;
export const ticketPriorities = ["low", "medium", "high", "urgent"] as const;
export type OrderFilters = { status?: string; order_id?: string };
export type TicketFilters = { status?: TicketStatus; priority?: TicketPriority; order_id?: string };

export function orderFilters(params: Params): OrderFilters {
  return {
    status: orderStatuses.find((value) => value === params.status),
    order_id: uuidParam(params.order_id) ?? undefined,
  };
}

export function ticketFilters(params: Params): TicketFilters {
  return {
    status: ticketStatuses.find((value) => value === params.status),
    priority: ticketPriorities.find((value) => value === params.priority),
    order_id: uuidParam(params.order_id) ?? undefined,
  };
}

export function pageHref(path: string, offset: number, param = "offset", filters: Record<string, string | undefined> = {}): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) if (value) query.set(key, value);
  if (offset) query.set(param, String(offset));
  return query.size ? `${path}?${query}` : path;
}

function customerView(path: string, offset?: number, filters: Record<string, string | undefined> = {}): string {
  const query = new URLSearchParams({ customer_view: "true" });
  if (offset !== undefined) {
    query.set("limit", String(PAGE_SIZE));
    query.set("offset", String(offset));
  }
  for (const [key, value] of Object.entries(filters)) if (value) query.set(key, value);
  return `${path}?${query}`;
}

export function listOrders(token: string, offset = 0, signal?: AbortSignal,
  { include_item_summary, ...filters }: OrderFilters & { include_item_summary?: boolean } = {}) {
  return authenticatedJson<Page<OrderSummary>>(
    customerView("/orders", offset, { ...filters, include_item_summary: include_item_summary ? "true" : undefined }),
    token, { signal }, typeof window !== "undefined",
  );
}

export function getOrder(token: string, id: string, browser = false, signal?: AbortSignal) {
  return authenticatedJson<OrderDetail>(customerView(`/orders/${id}`), token, { signal }, browser);
}

export function listTickets(token: string, offset: number, filters?: TicketFilters) {
  return authenticatedJson<Page<Ticket>>(customerView("/tickets", offset, filters), token);
}

export function listAdminOrders(token: string, offset: number, filters: OrderFilters) {
  return authenticatedJson<Page<OrderSummary>>(pageHref("/orders", offset, "offset", {
    ...filters, limit: String(PAGE_SIZE), include_item_summary: "true", include_customer_label: "true",
  }), token);
}

export function getAdminOrder(token: string, id: string) {
  return authenticatedJson<OrderDetail>(`/orders/${id}?include_customer_label=true`, token);
}

export type FulfilmentTargetStatus = "processing" | "shipped" | "delivered";

export type FulfilmentAction = {
  targetStatus: FulfilmentTargetStatus;
  label: string;
  confirmTitle: string;
  confirmLabel: string;
};

const FULFILMENT_ACTIONS: Record<string, FulfilmentAction> = {
  confirmed: {
    targetStatus: "processing",
    label: "Mark as Processing",
    confirmTitle: "Confirm fulfilment update",
    confirmLabel: "Mark as Processing",
  },
  processing: {
    targetStatus: "shipped",
    label: "Mark as Shipped",
    confirmTitle: "Confirm fulfilment update",
    confirmLabel: "Mark as Shipped",
  },
  shipped: {
    targetStatus: "delivered",
    label: "Mark as Delivered",
    confirmTitle: "Confirm fulfilment update",
    confirmLabel: "Mark as Delivered",
  },
};

export function nextFulfilmentAction(status: string): FulfilmentAction | null {
  return FULFILMENT_ACTIONS[status] ?? null;
}

export function advanceAdminOrderStatus(
  token: string,
  id: string,
  targetStatus: FulfilmentTargetStatus,
  signal?: AbortSignal,
  browser = true,
) {
  return authenticatedJson<OrderDetail>(
    `/admin/orders/${id}/status`,
    token,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: targetStatus }),
      signal,
    },
    browser,
    true,
  );
}

export function getTicket(token: string, id: string) {
  return authenticatedJson<Ticket>(customerView(`/tickets/${id}`), token);
}

export function listTicketMessages(token: string, id: string, offset: number) {
  return authenticatedJson<Page<TicketMessage>>(customerView(`/tickets/${id}/messages`, offset), token);
}

export type TicketFields = {
  subject: string;
  description: string | null;
  order_id: string | null;
};
export type TicketAttempt = Readonly<TicketFields & { client_request_id: string }>;

export function prepareTicketAttempt(fields: TicketFields, key: string): TicketAttempt {
  return Object.freeze({
    subject: fields.subject.trim(),
    description: fields.description?.trim() || null,
    order_id: fields.order_id,
    client_request_id: key,
  });
}

export function validateTicketFields(fields: TicketFields): string | null {
  const subjectLength = [...fields.subject.trim()].length;
  if (subjectLength < 3 || subjectLength > 200) return "Enter a subject with 3 to 200 characters.";
  if ([...(fields.description?.trim() ?? "")].length > 5000) {
    return "Enter a description with at most 5,000 characters.";
  }
  return null;
}

export function createTicket(token: string, attempt: TicketAttempt, signal: AbortSignal) {
  return authenticatedJson<Ticket>("/tickets", token, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(attempt),
    signal,
  }, true);
}

export const ORDER_STEPS = ["pending", "confirmed", "processing", "shipped", "delivered"];

export function statusLabel(status: string) {
  return status.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
}

export type PaymentOutcome = "succeeded" | "failed";
export type PaymentStatus = "pending" | "succeeded" | "failed";

export type PaymentAttempt = {
  id: string;
  order_id: string;
  customer_id: string;
  amount: string;
  currency: string;
  status: PaymentStatus;
  failure_reason: string | null;
  client_request_id: string;
  created_at: string;
};

export type PaymentSimulateRequest = {
  outcome: PaymentOutcome;
  client_request_id: string;
  failure_reason?: string;
};

export type PaymentSimulationResponse = {
  payment: PaymentAttempt;
  order: OrderSummary;
  replayed: boolean;
};

export type PaymentListResponse = {
  items: PaymentAttempt[];
};

export function simulateOrderPayment(
  token: string,
  orderId: string,
  payload: PaymentSimulateRequest,
  signal?: AbortSignal,
  browser = true,
): Promise<PaymentSimulationResponse> {
  return authenticatedJson<PaymentSimulationResponse>(
    `/orders/${encodeURIComponent(orderId)}/payments`,
    token,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    },
    browser,
    true,
  );
}

export function listOrderPayments(
  token: string,
  orderId: string,
  signal?: AbortSignal,
  browser = typeof window !== "undefined",
): Promise<PaymentListResponse> {
  return authenticatedJson<PaymentListResponse>(
    `/orders/${encodeURIComponent(orderId)}/payments`,
    token,
    { signal },
    browser,
    true,
  );
}

export function getRemainingExpiryMs(
  expiresAt?: string | null,
  nowMs = Date.now(),
): number | null {
  if (!expiresAt) return null;
  const parsed = Date.parse(expiresAt);
  if (!Number.isFinite(parsed)) return null;
  return Math.max(0, parsed - nowMs);
}

export function isOrderPayable(
  status: string,
  expiresAt?: string | null,
  nowMs = Date.now(),
): boolean {
  if (status !== "pending") return false;
  const remaining = getRemainingExpiryMs(expiresAt, nowMs);
  return remaining === null || remaining > 0;
}

export function formatCountdown(remainingMs: number): string {
  const totalSeconds = Math.max(0, Math.ceil(remainingMs / 1000));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;
  const mm = String(minutes).padStart(2, "0");
  const ss = String(seconds).padStart(2, "0");
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

export function isUncertainPaymentError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status >= 500;
  }
  return !(error instanceof DOMException && error.name === "AbortError");
}

export function createPaymentAttemptPayload(
  outcome: PaymentOutcome,
  existingUncertain: PaymentSimulateRequest | null,
  failureReason = "Simulated payment failure",
): PaymentSimulateRequest {
  if (existingUncertain) {
    return existingUncertain;
  }
  return outcome === "failed"
    ? {
        outcome,
        client_request_id: crypto.randomUUID(),
        failure_reason: failureReason,
      }
    : {
        outcome,
        client_request_id: crypto.randomUUID(),
      };
}

export type RefundDisposition = "pending_review" | "internally_approved" | "rejected";
export type RefundSettlement = "not_settled" | "pending_settlement" | "settled" | "failed";

export type RefundDecisionSummary = {
  id: string;
  order_id: string;
  source_type?: string | null;
  currency: string;
  calculated_amount: string;
  reserved_amount: string;
  disposition: RefundDisposition;
  reason: string;
  settlement: RefundSettlement;
  settled_at?: string | null;
  settlement_ref?: string | null;
  escalation_id?: string | null;
  decided_at: string;
};

export type ReturnInventoryDisposition = "pending_inspection" | "restocked" | "damaged_discarded";
export type ReturnStatus = "requested" | "approved" | "rejected" | "completed";

export type ReturnRecord = {
  id: string;
  order_id: string;
  customer_id: string;
  ticket_id?: string | null;
  reason: string;
  status: ReturnStatus;
  inventory_disposition: ReturnInventoryDisposition;
  restocked_at?: string | null;
  created_at: string;
  updated_at: string;
};

export type OrderCancellationSummary = {
  reason?: string | null;
  created_at: string;
};

export type OrderLifecycle = {
  order_id: string;
  cancellation: OrderCancellationSummary | null;
  returns: ReturnRecord[];
  refund_decisions: RefundDecisionSummary[];
};

export type OrderCancelRequest = {
  client_request_id: string;
  reason?: string;
};

export type OrderCancellationResponse = {
  order: OrderSummary;
  stock_restored: boolean;
  refund_decision: RefundDecisionSummary | null;
  replayed: boolean;
};

export type OrderReturnRequest = {
  client_request_id: string;
  reason: string;
};

export type OrderReturnResponse = {
  return_request: ReturnRecord;
  order: OrderSummary;
  refund_decision: RefundDecisionSummary;
  replayed: boolean;
};

export function isOrderCancellable(status: string): boolean {
  return status === "pending" || status === "confirmed";
}

export function isOrderReturnable(status: string, returns: ReturnRecord[]): boolean {
  if (status !== "delivered") return false;
  return !returns.some(
    (entry) => entry.status === "requested" || entry.status === "approved" || entry.status === "completed",
  );
}

export function validateOptionalCancelReason(reason: string): string | null {
  const trimmed = reason.trim();
  if (!trimmed) return null;
  if (new TextEncoder().encode(trimmed).length > 500) {
    return "Cancellation reason must be 500 bytes or fewer.";
  }
  return null;
}

export function validateRequiredReturnReason(reason: string): string | null {
  const trimmed = reason.trim();
  if (!trimmed) return "Enter a return reason.";
  if ([...trimmed].length > 1000) {
    return "Return reason must be 1,000 characters or fewer.";
  }
  return null;
}

export function createOrderCancelPayload(
  reason: string,
  existingUncertain: OrderCancelRequest | null,
): OrderCancelRequest {
  if (existingUncertain) return existingUncertain;
  const trimmed = reason.trim();
  return trimmed
    ? { client_request_id: crypto.randomUUID(), reason: trimmed }
    : { client_request_id: crypto.randomUUID() };
}

export function createOrderReturnPayload(
  reason: string,
  existingUncertain: OrderReturnRequest | null,
): OrderReturnRequest {
  if (existingUncertain) return existingUncertain;
  return {
    client_request_id: crypto.randomUUID(),
    reason: reason.trim(),
  };
}

export function getOrderLifecycle(
  token: string,
  orderId: string,
  customerView = true,
  signal?: AbortSignal,
  browser = typeof window !== "undefined",
): Promise<OrderLifecycle> {
  const query = customerView ? "?customer_view=true" : "";
  return authenticatedJson<OrderLifecycle>(
    `/orders/${encodeURIComponent(orderId)}/lifecycle${query}`,
    token,
    { signal },
    browser,
    true,
  );
}

export function cancelCustomerOrder(
  token: string,
  orderId: string,
  payload: OrderCancelRequest,
  signal?: AbortSignal,
  browser = true,
): Promise<OrderCancellationResponse> {
  return authenticatedJson<OrderCancellationResponse>(
    `/orders/${encodeURIComponent(orderId)}/cancel`,
    token,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    },
    browser,
    true,
  );
}

export function requestCustomerReturn(
  token: string,
  orderId: string,
  payload: OrderReturnRequest,
  signal?: AbortSignal,
  browser = true,
): Promise<OrderReturnResponse> {
  return authenticatedJson<OrderReturnResponse>(
    `/orders/${encodeURIComponent(orderId)}/returns`,
    token,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    },
    browser,
    true,
  );
}

export function disposeAdminReturn(
  token: string,
  returnId: string,
  disposition: "restocked" | "damaged_discarded",
  signal?: AbortSignal,
  browser = true,
): Promise<ReturnRecord> {
  return authenticatedJson<ReturnRecord>(
    `/admin/returns/${encodeURIComponent(returnId)}/disposition`,
    token,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ disposition }),
      signal,
    },
    browser,
    true,
  );
}
