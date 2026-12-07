"use server";

import { requireAdmin } from "@/lib/admin-session";
import { ApiError } from "@/lib/api";
import { askKnowledge, KNOWLEDGE_QUERY_MAX_BYTES, type KnowledgeAnswer } from "@/lib/knowledge-assistant";

export type KnowledgeState = { query?: string; result?: KnowledgeAnswer; error?: string };

export async function submitKnowledge(_: KnowledgeState, form: FormData): Promise<KnowledgeState> {
  const access = await requireAdmin("/dashboard/knowledge-assistant");
  if (access.kind !== "admin") return { error: "Administrator access could not be verified." };
  const query = form.get("query");
  if (typeof query !== "string" || query.length > KNOWLEDGE_QUERY_MAX_BYTES || !query.trim() ||
      new TextEncoder().encode(query).length > KNOWLEDGE_QUERY_MAX_BYTES) {
    return { error: "Enter a question of at most 3,200 UTF-8 bytes." };
  }
  try {
    return { query, result: await askKnowledge(access.token, query) };
  } catch (error) {
    const status = error instanceof ApiError ? error.status : 0;
    if (status === 422) return { error: "Enter a valid question of at most 3,200 UTF-8 bytes." };
    if (status === 401 || status === 403) return { error: "Administrator access could not be verified." };
    if (status === 429) return { error: "Knowledge queries are temporarily limited. Try again later." };
    return { error: "Could not answer the question. Try again." };
  }
}
