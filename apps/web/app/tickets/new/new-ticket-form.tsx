"use client";

import { useRouter } from "next/navigation";
import type { OrderSummary } from "@/lib/commerce";
import { TicketEditor } from "../ticket-editor";

export function completeNewTicketNavigation(
  router: { replace: (href: string) => void; refresh: () => void },
  ticketId: string,
) {
  router.replace(`/tickets/${ticketId}`);
  router.refresh();
}

export function NewTicketForm({ accountId, order }: {
  accountId: string;
  order: Pick<OrderSummary, "id" | "status"> | null;
}) {
  const router = useRouter();
  return <TicketEditor accountId={accountId} initialOrder={order} confirmLabel="Create ticket"
    onCancel={() => router.push("/tickets")}
    onSuccess={(ticket) => completeNewTicketNavigation(router, ticket.id)} />;
}
