import { authenticatedJson } from "./api";
import { PAGE_SIZE, pageHref, type OrderSummary, type Page, type Ticket, type TicketFilters, type TicketMessage } from "./commerce";

type AdminTicketMessage = TicketMessage & { is_internal: boolean };

export type HandoffState = {
  status: Ticket["status"];
  priority: Ticket["priority"];
  assignment: { type: Ticket["assigned_to_type"]; admin_id: string | null };
  expected_state: string;
  processing: {
    state: "idle" | "queued" | "processing" | "paused";
    latest_generation: number | null;
    latest_job_status: string | null;
    latest_job_outcome: string | null;
    active: boolean;
  };
  review: {
    pending: boolean;
    pending_count: number;
    latest_decision: { outcome: "approved" | "rejected" | "acknowledged"; decided_at: string } | null;
  };
  resolution: { allowed: boolean; blocked_reason: string | null };
  reply: { can_message: boolean; can_request_reply: boolean; awaiting_customer: boolean; clarification_id: string | null };
  takeover: { eligible: boolean; reason: string | null };
  return_to_ai: { eligible: boolean; reason: string | null; input_message_id: string | null; work_scope: "nonfinancial" };
};

function pageQuery(offset: number) {
  return `?limit=${PAGE_SIZE}&offset=${offset}`;
}

export function listAdminTickets(token: string, offset: number, filters: TicketFilters) {
  return authenticatedJson<Page<Ticket>>(pageHref("/tickets", offset, "offset", {
    ...filters, limit: String(PAGE_SIZE), include_customer_label: "true",
  }), token);
}

export function getAdminTicket(token: string, id: string) {
  return authenticatedJson<Ticket>(`/tickets/${id}?include_customer_label=true`, token);
}

export function listAdminTicketMessages(token: string, id: string, offset: number) {
  return authenticatedJson<Page<AdminTicketMessage>>(`/tickets/${id}/messages${pageQuery(offset)}`, token);
}

export function getHandoffState(token: string, id: string) {
  return authenticatedJson<HandoffState>(`/admin/tickets/${id}/handoff-state`, token);
}

export function getAdminTicketOrder(token: string, id: string) {
  return authenticatedJson<OrderSummary>(`/orders/${id}`, token);
}

export function updateAdminTicket(token: string, id: string, update: { status?: "resolved"; priority?: Ticket["priority"] },
  signal: AbortSignal) {
  return authenticatedJson<Ticket>(`/tickets/${id}`, token, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(update),
    signal,
  }, true, true);
}

export function assignmentLabel(type: Ticket["assigned_to_type"], assignee: string | null, accountId: string) {
  return type === "ai" ? "AI assigned" : assignee === accountId ? "Assigned to you" : "Assigned to another administrator";
}

export function handoffBlock(reason: string | null): string {
  switch (reason) {
    case "already_owned": return "You already own this ticket.";
    case "owned_by_other": return "This ticket is assigned to another administrator.";
    case "not_owner": return "Only the assigned administrator can return this ticket to AI.";
    case "pending_review": return "Decide the pending review before continuing.";
    case "ineligible_state": return "This action is unavailable in the current ticket status.";
    case "no_predecessor": return "There is no previous AI processing generation.";
    case "job_active": return "A processing job is still active.";
    case "no_new_input": return "No new customer message qualifies as input for another AI job.";
    case "review_pending": return "A review is still pending.";
    case "financial_review_pending": return "A pending financial record blocks this action. An obsolete proposal may no longer be decidable.";
    case "refund_unsettled": return "The approved refund has not settled.";
    case "remedy_outstanding": return "A support remedy is still outstanding.";
    case "fulfillment_outstanding": return "Fulfillment is still outstanding.";
    default: return "This action is currently unavailable.";
  }
}
