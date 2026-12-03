import { authenticatedJson } from "./api";

type TicketStatus = "open" | "in_progress" | "waiting_customer" | "escalated" | "resolved" | "closed";

export type AdminOverview = {
  as_of: string;
  tickets: {
    by_status: Record<TicketStatus, number>;
    by_assignment: { ai: number; admin: number };
  };
  escalations: {
    pending: number;
    recent_pending: { id: string; created_at: string }[];
  };
  jobs: {
    due_queued: number;
    delayed_queued: number;
    running_live: number;
    running_expired: number;
    paused: number;
  };
  documents: { ready: number; processing: number; failed: number };
};

export function getAdminOverview(token: string) {
  return authenticatedJson<AdminOverview>("/admin/overview", token, {
    signal: AbortSignal.timeout(10_000),
  });
}
