import { ApiError, authenticatedJson, authenticatedRequest } from "./api";
import { parseOffset } from "./commerce";

export const maxDocumentOffset = 100_000;

export function parseDocumentOffset(value: string | string[] | undefined): number {
  const offset = parseOffset(value);
  return offset <= maxDocumentOffset ? offset : 0;
}

export type DocumentStatus = "processing" | "ready" | "failed";
export type DocumentVisibility = "public" | "internal";
export type ClaimObservation = "live" | "expired" | "unclaimed";

export type AdminDocument = {
  id: string;
  title: string;
  visibility: DocumentVisibility;
  status: DocumentStatus;
  version: number;
  created_at: string;
  updated_at: string;
  failure_stage: string | null;
  failure_message: string | null;
  ingestion_claim: ClaimObservation | null;
};

export type AdminDocumentList = {
  as_of: string;
  limit: number;
  offset: number;
  total: number;
  items: AdminDocument[];
};

export type AdminDocumentFilters = {
  status?: DocumentStatus;
  visibility?: DocumentVisibility;
};

const statuses: readonly DocumentStatus[] = ["processing", "ready", "failed"];
const visibilities: readonly DocumentVisibility[] = ["public", "internal"];

export function documentFilters(
  status: string | string[] | undefined,
  visibility: string | string[] | undefined,
): AdminDocumentFilters {
  return {
    ...(typeof status === "string" && statuses.includes(status as DocumentStatus)
      ? { status: status as DocumentStatus } : {}),
    ...(typeof visibility === "string" && visibilities.includes(visibility as DocumentVisibility)
      ? { visibility: visibility as DocumentVisibility } : {}),
  };
}

export function documentsHref(path: string, offset: number, filters: AdminDocumentFilters): string {
  const params = new URLSearchParams();
  if (filters.status) params.set("status", filters.status);
  if (filters.visibility) params.set("visibility", filters.visibility);
  if (offset) params.set("offset", String(offset));
  const query = params.toString();
  return query ? `${path}?${query}` : path;
}

export function listAdminDocuments(token: string, offset: number, filters: AdminDocumentFilters) {
  const params = new URLSearchParams({ offset: String(offset) });
  if (filters.status) params.set("status", filters.status);
  if (filters.visibility) params.set("visibility", filters.visibility);
  return authenticatedJson<AdminDocumentList>(`/admin/documents?${params}`, token);
}

export function findAdminDocument(token: string, id: string, signal?: AbortSignal) {
  const params = new URLSearchParams({ limit: "1", offset: "0", id });
  return authenticatedJson<AdminDocumentList>(`/admin/documents?${params}`, token, { signal }, true)
    .then((page) => page.items[0] ?? null);
}

export function uploadAdminDocument(
  token: string, file: File, visibility: DocumentVisibility, signal: AbortSignal,
) {
  const body = new FormData();
  body.append("file", file);
  body.append("visibility", visibility);
  // The browser sets the multipart boundary; a manual Content-Type would break it.
  return authenticatedJson<AdminDocument>("/admin/documents", token, {
    method: "POST", body, signal,
  }, true, true);
}

export function updateAdminDocumentVisibility(
  token: string, id: string, visibility: DocumentVisibility, signal: AbortSignal,
) {
  return authenticatedJson<AdminDocument>(`/admin/documents/${id}`, token, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ visibility }),
    signal,
  }, true, true);
}

export async function deleteAdminDocument(token: string, id: string, signal: AbortSignal) {
  const response = await authenticatedRequest(`/admin/documents/${id}`, token, {
    method: "DELETE", signal,
  }, true);
  if (response.status === 204) return "deleted" as const;
  const body = response.ok ? null : await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiError(response.status, typeof body?.detail === "string" ? body.detail : undefined);
  }
  return "unexpected" as const;
}

export type AiOperations = {
  as_of: string;
  queue: {
    active: number;
    due_queued: number;
    delayed_queued: number;
    running_live: number;
    running_expired: number;
    paused: number;
    global_limit: number | null;
    available_slots: number | null;
    diagnostics: {
      ticket_id: string;
      generation: number;
      status: "queued" | "running";
      attempt_count: number;
      available_at: string;
      lease_expires_at: string | null;
      failure_code: string | null;
      updated_at: string;
    }[];
  };
  budgets: {
    scope: "generation" | "embedding";
    state: "configured" | "not_configured";
    policy: {
      model: string;
      rpm: number;
      tpm: number;
      rpd: number | null;
      max_active: number;
      minute_resets_at: string;
      pacific_day: string;
      day_resets_at: string;
      requests_minute: number;
      charged_input_tokens_minute: number;
      requests_day: number;
      active_permits: number;
      cooldown_state: "none" | "active" | "expired";
      cooldown_until: string | null;
    } | null;
  }[];
  worker_health: "unknown";
  metrics: {
    as_of: string;
    provider_logical_calls: number;
    retry_failures: Record<"timeout" | "rate_limited" | "transient" | "fatal", number>;
    guardrail_observations: Record<
      "provider_budget" | "provider_cooldown" | "provider_budget_unavailable", number
    >;
    ingestion_outcomes: Record<"succeeded" | "failed" | "caller_cancelled", number>;
    ingestion_durations: Record<
      "succeeded" | "failed" | "caller_cancelled",
      { count: number; sum_seconds: number; max_seconds: number }
    >;
  } | null;
};

export function getAdminOperations(token: string) {
  return authenticatedJson<AiOperations>("/admin/ai-operations", token, {
    signal: AbortSignal.timeout(10_000),
  });
}
