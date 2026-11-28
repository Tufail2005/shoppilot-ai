import { uuidParam } from "./commerce";

export function chatHref(order: string | null, conversation: string | null): string {
  const query = new URLSearchParams();
  if (order) query.set("order", order);
  if (conversation) query.set("c", conversation);
  return query.size ? `/chat?${query}` : "/chat";
}

export function chatLocation(search: { order?: unknown; c?: unknown }) {
  return {
    order: uuidParam(search.order),
    conversation: uuidParam(search.c),
    requestedOrder: search.order !== undefined,
    requestedConversation: search.c !== undefined,
  };
}
