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
        <Link href="/tickets" prefetch={false} className="underline">Back to tickets</Link>
        <h1 className="text-3xl font-semibold">Create a support ticket</h1>
        <section className={commerceCard}>
          {requestedOrder !== undefined && !order && <p role="status">
            {unavailable ? "Could not verify the selected order. Refresh to retry or continue without it."
              : "The selected order is unavailable. Choose another order or continue without one."}
          </p>}
          <NewTicketForm accountId={access.me.id} order={order} />
        </section>
      </main>
    </CustomerPage>
  );
}
