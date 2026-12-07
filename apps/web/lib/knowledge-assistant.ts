import { authenticatedJson } from "./api";

export const KNOWLEDGE_QUERY_MAX_BYTES = 3200;

export type KnowledgeAnswer = {
  answer: string;
  citations: { number: number; chunk_id: string; document_id: string; document_title: string; chunk_index: number }[];
};

export function askKnowledge(token: string, query: string) {
  return authenticatedJson<KnowledgeAnswer>("/rag/query", token, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ query }),
  });
}
