import { authenticatedJson } from "./api";

export type Page<T> = { items: T[]; total: number; limit: number; offset: number };
export const PAGE_SIZE = 20;

export type OrderSummary = {
  id: string;
  customer_id: string;
  status: string;
  total: string;
  created_at: string;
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

export function pageHref(path: string, offset: number, param = "offset"): string {
  return offset ? `${path}?${param}=${offset}` : path;
}

function customerView(path: string, offset?: number): string {
  const query = new URLSearchParams({ customer_view: "true" });
  if (offset !== undefined) {
    query.set("limit", String(PAGE_SIZE));
    query.set("offset", String(offset));
  }
  return `${path}?${query}`;
}

export function listOrders(token: string, offset = 0, signal?: AbortSignal) {
  return authenticatedJson<Page<OrderSummary>>(
    customerView("/orders", offset), token, { signal }, typeof window !== "undefined",
  );
}

export function getOrder(token: string, id: string) {
  return authenticatedJson<OrderDetail>(customerView(`/orders/${id}`), token);
}

export function listTickets(token: string, offset: number) {
  return authenticatedJson<Page<Ticket>>(customerView("/tickets", offset), token);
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
