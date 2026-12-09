import { uuidParam } from "./commerce";

export function chatHref(
  order: string | null,
  conversation: string | null,
  product: string | null = null,
): string {
  const query = new URLSearchParams();
  if (order) query.set("order", order);
  if (product) query.set("product", product);
  if (conversation) query.set("c", conversation);
  return query.size ? `/chat?${query}` : "/chat";
}

export function chatLocation(search: { order?: unknown; product?: unknown; c?: unknown }) {
  return {
    order: uuidParam(search.order),
    product: uuidParam(search.product),
    conversation: uuidParam(search.c),
    requestedOrder: search.order !== undefined,
    requestedProduct: search.product !== undefined,
    requestedConversation: search.c !== undefined,
  };
}
