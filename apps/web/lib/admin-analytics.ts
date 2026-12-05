import { authenticatedJson } from "./api";

export const presets = ["1d", "7d", "30d"] as const;
export type Preset = typeof presets[number];
type Share = number | null;
type Percentiles = { n: number; median_seconds: number | null; p90_seconds: number | null };
type ResolutionTime = Percentiles & {
  missing_creation: number; invalid_duration: number; earlier_resolution_unobserved: number;
};
type TicketActivity = {
  first_recorded_resolved: number; resolution_events: number; reopen_events: number; close_events: number;
  resolution_time: ResolutionTime;
};
type Feedback = {
  eligible: number; rated: number; positive: number; negative: number; positive_share: Share; rated_share: Share;
};
type Chat = {
  conversations_created: number; completed_turns: number; conversations_with_completed_turns: number;
  average_completed_turns: number | null; cited_replies: number; citation_share: Share; feedback: Feedback;
};
type Decisions = { approved: number; rejected: number; acknowledged: number; superseded: number };
type HumanActions = { takeovers: number; public_replies: number; returns_to_ai: number };
type Window = { start_at: string; end_at: string };
export type Daily = TicketActivity & Chat & Decisions & HumanActions & {
  date: string; partial: false; tickets_created: number; escalation_proposals: number;
  unique_escalated_tickets: number;
};
type ToolOutcome = "ok" | "empty" | "incomplete" | "created" | "replayed" | "invalid_input" | "denied"
  | "not_found" | "ambiguous" | "unsupported" | "unavailable" | "timeout" | "cancelled";
type ToolGroup = {
  scope: "chat" | "ticket_confirmation" | "ticket_investigation"; tool: string;
  recorded: number; outcomes: Partial<Record<ToolOutcome, number>>; success_share: number;
  operational_issue_share: number; latency_n: number; mean_ms: number | null;
  median_ms: number | null; p95_ms: number | null;
};
type Coverage = {
  status: "full" | "limited" | "unavailable"; reason_codes: string[]; source_phase: number | null;
  covered_from: string | null;
};
export type AdminAnalytics = {
  range: Window & { as_of: string; partial_last_day: false; selection: Preset; timezone: "UTC" };
  tickets: TicketActivity & { created: number };
  attribution: {
    total: number; ai_only: number; human_involved: number; unknown: number;
    ai_only_share: Share; human_involved_share: Share; unknown_share: Share; known_share: Share;
  };
  escalations: Decisions & {
    proposals: number; unique_tickets: number; decision_time: Percentiles & { excluded: number };
  };
  human: HumanActions & { tickets_with_action: number };
  worker: {
    retained_jobs_created: number; retained_jobs_first_claimed: number; succeeded: number; failed: number;
    cancelled: number; resolved: number; waiting_customer: number; escalated: number; claim_events: number;
    retry_scheduled_events: number; lease_expiry_recovery_events: number;
  };
  chat: Chat;
  daily: Daily[];
  tools: { worker_window: Window | null; excluded_unclassifiable: number; groups: ToolGroup[] };
  provider: { status: "unavailable"; reason: "no_durable_provider_history" };
  coverage: Record<"ticket_creation" | "resolution" | "escalations" | "human" | "worker" | "chat" |
    "feedback" | "tools" | "provider" | "security", Coverage>;
};

export function getAdminAnalytics(token: string, query: URLSearchParams, signal: AbortSignal) {
  const search = query.toString();
  return authenticatedJson<AdminAnalytics>(`/admin/analytics${search ? `?${search}` : ""}`, token, { signal });
}

export function analyticsPreset(range: string | string[] | undefined): Preset {
  return presets.find((preset) => preset === range) ?? "30d";
}
