import Link from "next/link";

import { commerceCard, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { ApiError } from "@/lib/api";
import { getOrder, uuidParam } from "@/lib/commerce";
import { requireCustomer } from "@/lib/customer-session";
import { NewTicketForm } from "./new-ticket-form";

export default async function NewTicketPage({ searchParams }: PageProps<"/tickets/new">) {
  const { order: requestedOrder } = await searchParams;
  const orderId = uuidParam(requestedOrder);
  const access = await requireCustomer(orderId ? `/tickets/new?order=${orderId}` : "/tickets/new");
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;

  const result = orderId ? await getOrder(access.token, orderId).catch((error: unknown) => ({ error })) : null;
  const order = result && !("error" in result) ? { id: result.id, status: result.status } : null;
  const unavailable = result && "error" in result && !(result.error instanceof ApiError && result.error.status === 404);

  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <Link href="/tickets" prefetch={false} className="text-sm font-medium text-[var(--accent)] hover:underline">Back to tickets</Link>
        <header className="space-y-1">
          <h1>Create a support ticket</h1>
          <p className="sp-muted text-sm">Tell us about your issue so we can help.</p>
        </header>
        <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
          <section className={commerceCard} aria-label="Ticket form">
            {requestedOrder !== undefined && !order && <p role="status" className="mb-3 rounded-lg bg-[var(--canvas)] p-3 text-sm">
              {unavailable ? "Could not verify the selected order. Refresh to retry or continue without it."
                : "The selected order is unavailable. Choose another order or continue without one."}
            </p>}
            <NewTicketForm key={`${access.me.id}:${order?.id ?? ""}`} accountId={access.me.id} order={order} />
          </section>
          <aside className={commerceCard} aria-labelledby="ticket-hints">
            <h2 id="ticket-hints" className="font-semibold">Common issues</h2>
            <ul className="sp-muted list-disc space-y-2 pl-5 text-sm">
              <li>Damaged or missing items</li>
              <li>Order delivery problems</li>
              <li>Returns and refund questions</li>
              <li>Product or payment questions</li>
            </ul>
            <p className="sp-muted border-t border-[var(--line)] pt-2 text-sm">Include relevant details, but never share passwords or full card numbers.</p>
          </aside>
        </div>
      </main>
    </CustomerPage>
  );
}
