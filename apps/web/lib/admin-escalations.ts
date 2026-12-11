import { authenticatedJson } from "./api";
import { PAGE_SIZE, parseOffset, type Page, type Ticket } from "./commerce";

export const escalationStatuses = ["pending", "approved", "rejected", "acknowledged", "superseded", "resolved"] as const;
export const escalationTypes = ["refund_decision", "fulfillment_review", "verify_facts", "support_remedy"] as const;
type Status = typeof escalationStatuses[number];
type EscalationType = typeof escalationTypes[number];
export type DecisionAction = "approve" | "reject" | "acknowledge";
type ReviewState = "actionable" | "stale" | "invalid" | "terminal" | "legacy";

type QueueItem = {
  id: string;
  scope?: "ticket" | "commerce";
  type: EscalationType;
  status: Status;
  ticket_id: string | null;
  ticket_status: Ticket["status"] | null;
  order_id?: string | null;
  source_type?: string | null;
  review_state: ReviewState;
  actions?: DecisionAction[];
  reason: string | null;
  created_at: string;
};

export type EscalationDetail = {
  id: string;
  scope: "ticket" | "commerce" | "conversation";
  type: string;
  status: Status;
  created_at: string;
  resolved_at: string | null;
  resolved_by: string | null;
  review: { state: ReviewState; actions: DecisionAction[]; financial_execution_available: boolean };
  proposal: { required_decision: EscalationType | null; reason: string | null; order_id: string | null; fingerprint: string };
  ticket: Pick<Ticket, "id" | "subject" | "status" | "assigned_to_type"> & { assigned_admin_id: string | null } | null;
  order: { id: string; status: string; total: string } | null;
  job: { id: string; generation: number; status: string; outcome: string | null } | null;
  refund: {
    decision_id?: string;
    disposition: string;
    reason?: string;
    currency: string;
    calculated_amount: string | null;
    reserved_amount: string;
    settlement: string;
    settled_at?: string | null;
    settlement_ref?: string | null;
    decided_at?: string;
  } | null;
  message: { content: string; created_at: string; citations: { chunk_id: string; document_title: string }[] | null } | null;
};

export const maxEscalationOffset = 100_000;
const queuePath = "/dashboard/escalations";

export function escalationFilters(query: Record<string, string | string[] | undefined>) {
  const offset = parseOffset(query.offset);
  return {
    status: escalationStatuses.find((value) => value === query.status) ?? "pending",
    type: escalationTypes.find((value) => value === query.type),
    offset: offset <= maxEscalationOffset ? offset : 0,
  };
}

type Filters = ReturnType<typeof escalationFilters>;

function filtersQuery(filters: Filters) {
  const query = new URLSearchParams({ status: filters.status });
  if (filters.type) query.set("type", filters.type);
  if (filters.offset) query.set("offset", String(filters.offset));
  return query;
}

export function escalationQueueHref(filters: Filters) {
  return `${queuePath}?${filtersQuery(filters)}`;
}

export function listEscalations(token: string, filters: Filters) {
  const query = filtersQuery(filters);
  query.set("limit", String(PAGE_SIZE));
  return authenticatedJson<Page<QueueItem>>(`/admin/escalations?${query}`, token);
}

export function getEscalation(token: string, id: string) {
  return authenticatedJson<EscalationDetail>(`/admin/escalations/${id}`, token);
}

export const escalationStatusLabel = (status: Status) => status === "resolved" ? "Legacy resolved" :
  status.charAt(0).toUpperCase() + status.slice(1);

export const decisionActions = (review: EscalationDetail["review"]) =>
  review.state === "actionable" ? review.actions : [];
