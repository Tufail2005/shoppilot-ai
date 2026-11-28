import Link from "next/link";
import { notFound } from "next/navigation";

import { CommerceFailure, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { getOrder, ORDER_STEPS, statusLabel, uuidParam } from "@/lib/commerce";
import { requireCustomer } from "@/lib/customer-session";

export default async function OrderPage({ params }: PageProps<"/orders/[id]">) {
  const id = uuidParam((await params).id);
  const href = id ? `/orders/${id}` : "/orders";
  const access = await requireCustomer(href);
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;
  if (!id) notFound();

  const result = await getOrder(access.token, id).catch((error: unknown) => ({ error }));
  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <Link href="/orders" prefetch={false} className="underline">Back to orders</Link>
        {"error" in result ? <CommerceFailure error={result.error} href={href} resource="this order" detail /> : (
          <>
            <header className="space-y-2">
              <h1 className="text-3xl font-semibold">Order details</h1>
              <p className="break-all">{result.id}</p>
              <p>Placed: <Timestamp value={result.created_at} /></p>
              <p>Current status: <strong>{statusLabel(result.status)}</strong></p>
            </header>
            {ORDER_STEPS.includes(result.status) && (
              <section className={commerceCard} aria-labelledby="order-progress">
                <h2 id="order-progress" className="font-semibold">Order progress</h2>
                <ol className="flex flex-wrap gap-2">
                  {ORDER_STEPS.map((status) => (
                    <li key={status} aria-current={status === result.status ? "step" : undefined}
                      className={status === result.status ? "rounded-full bg-slate-900 px-3 py-1 text-white" : "rounded-full bg-slate-100 px-3 py-1"}>
                      {statusLabel(status)}
                    </li>
                  ))}
                </ol>
                <p className="text-sm text-slate-600">Typical order stages. Only the current status is recorded here.</p>
              </section>
            )}
            <section className={commerceCard}>
              <h2 className="text-xl font-semibold">Order items</h2>
              {!result.items.length ? <p>This order has no recorded items.</p> : (
                <ul className="divide-y divide-slate-200">
                  {result.items.map((item) => (
                    <li key={item.id} className="flex flex-wrap justify-between gap-3 py-3">
                      <div>
                        <p className="font-medium">{item.product_name}</p>
                        <p>SKU: {item.product_sku}</p>
                      </div>
                      <div>Quantity: {item.quantity}<br />Purchase price: {item.price}<br />Line total: {item.line_total}</div>
                    </li>
                  ))}
                </ul>
              )}
              <p className="font-semibold">Order total: {result.total}</p>
            </section>
            <div className="flex flex-wrap gap-4">
              <Link href={`/chat?order=${result.id}`} prefetch={false} className="underline">Ask AI about this order</Link>
              <Link href={`/tickets/new?order=${result.id}`} prefetch={false} className="underline">
                Create a support ticket
              </Link>
            </div>
          </>
        )}
      </main>
    </CustomerPage>
  );
}
