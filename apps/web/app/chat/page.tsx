import type { Metadata } from "next";

import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { ApiError, authenticatedJson, getProduct } from "@/lib/api";
import { chatHref, chatLocation } from "@/lib/chat-location";
import type { Conversation } from "@/lib/chat";
import { getOrder } from "@/lib/commerce";
import { requireCustomer } from "@/lib/customer-session";
import { ChatClient } from "./chat-client";

export const metadata: Metadata = {
  title: "Support chat",
  description: "Ask ShopPilot AI about products, orders, store policies, cancellations, returns, refunds, and support tickets.",
};

function resourceNotice(error: unknown, resource: string) {
  return error instanceof ApiError && error.status === 404
    ? `That ${resource} is unavailable.`
    : `Could not verify the ${resource}. Refresh to try again.`;
}

export default async function ChatPage({ searchParams }: PageProps<"/chat">) {
  const { order, product, conversation, requestedOrder, requestedProduct, requestedConversation } = chatLocation(await searchParams);
  const href = chatHref(order, conversation, product);
  const access = await requireCustomer(href);
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;

  const [orderResult, productResult, conversationResult] = await Promise.all([
    order ? getOrder(access.token, order).catch((error: unknown) => ({ error })) : null,
    product ? getProduct(product).catch((error: unknown) => ({ error })) : null,
    conversation ? authenticatedJson<Conversation>(`/conversations/${conversation}`, access.token)
      .catch((error: unknown) => ({ error })) : null,
  ]);
  const verifiedOrder = orderResult && !("error" in orderResult)
    ? { id: orderResult.id, status: orderResult.status } : null;
  const verifiedProduct = productResult && !("error" in productResult)
    ? { id: productResult.id, name: productResult.name, sku: productResult.sku } : null;
  const verifiedConversation = conversationResult && !("error" in conversationResult)
    ? conversationResult.id : null;
  const notices = [
    orderResult && "error" in orderResult
      ? resourceNotice(orderResult.error, "order")
      : requestedOrder && !order ? "Invalid order selection." : null,
    productResult && "error" in productResult
      ? resourceNotice(productResult.error, "product")
      : requestedProduct && !product ? "Invalid product selection." : null,
    conversationResult && "error" in conversationResult
      ? resourceNotice(conversationResult.error, "conversation")
      : requestedConversation && !conversation ? "Invalid conversation selection." : null,
  ].filter((notice): notice is string => Boolean(notice));

  return (
    <CustomerPage me={access.me}>
      <ChatClient key={href} accountId={access.me.id} initialOrder={verifiedOrder}
        initialProduct={verifiedProduct}
        initialConversation={verifiedConversation} explicitWorkspace={requestedOrder || requestedProduct || requestedConversation}
        notices={notices} />
    </CustomerPage>
  );
}
