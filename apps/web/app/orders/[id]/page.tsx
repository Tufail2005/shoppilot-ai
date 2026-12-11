import Link from "next/link";
import { notFound } from "next/navigation";

import { CommerceFailure, StatusBadge, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { OrderLifecyclePanel } from "@/app/components/purchase/order-lifecycle-panel";
import { OrderPaymentPanel } from "@/app/components/purchase/order-payment-panel";
import { getOrder, getOrderLifecycle, listOrderPayments, ORDER_STEPS, statusLabel, uuidParam } from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { requireCustomer } from "@/lib/customer-session";

export default async function OrderPage({ params }: PageProps<"/orders/[id]">) {
  const id = uuidParam((await params).id);
  const href = id ? `/orders/${id}` : "/orders";
  const access = await requireCustomer(href);
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;
  if (!id) notFound();

  const [result, paymentsResult, lifecycleResult] = await Promise.all([
    getOrder(access.token, id).catch((error: unknown) => ({ error })),
    listOrderPayments(access.token, id, undefined, false).catch(() => null),
    getOrderLifecycle(access.token, id, true, undefined, false).catch(() => null),
  ]);
  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <Link href="/orders" prefetch={false} className="text-sm font-medium text-[var(--accent)] hover:underline">Back to orders</Link>
        {"error" in result ? <CommerceFailure error={result.error} href={href} resource="this order" detail /> : (
          <>
            <header className="flex flex-wrap items-start justify-between gap-3">
              <div className="min-w-0 space-y-1">
                <div className="sp-actions">
                  <h1>Order details</h1>
                  <StatusBadge value={result.status} />
                </div>
                <p className="sp-muted break-all text-sm">Order {result.id}</p>
                <p className="sp-muted text-sm">Placed: <Timestamp value={result.created_at} /></p>
              </div>
              <Link href={`/chat?order=${result.id}`} prefetch={false} className="sp-primary">Ask AI about this order</Link>
            </header>
            <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
              <div className="min-w-0 space-y-4">
                <section className={commerceCard} aria-labelledby="order-items">
                  <h2 id="order-items" className="text-lg font-semibold">Order items</h2>
                  {!result.items.length ? <p className="sp-muted text-sm">This order has no recorded items.</p> : (
                    <ul className="divide-y divide-[var(--line)]">
                      {result.items.map((item) => (
                        <li key={item.id} className="flex flex-wrap items-start justify-between gap-x-4 gap-y-2 py-3 text-sm">
                          <div className="min-w-0">
                            <p className="font-semibold [overflow-wrap:anywhere]">{item.product_name}</p>
                            <p className="sp-muted [overflow-wrap:anywhere]">SKU: {item.product_sku}</p>
                          </div>
                          <div className="tabular-nums sm:text-right">
                            <p>Quantity: {item.quantity}</p>
                            <p>Purchase price: {formatMoney(item.price, result.currency ?? "INR")}</p>
                            <p className="font-medium">Line total: {formatMoney(item.line_total, result.currency ?? "INR")}</p>
                          </div>
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
                {ORDER_STEPS.includes(result.status) && (
                  <section className={commerceCard} aria-labelledby="order-progress">
                    <h2 id="order-progress" className="text-lg font-semibold">Order progress</h2>
                    <ol className="grid gap-2 py-2 text-xs sm:grid-cols-5">
                      {ORDER_STEPS.map((status) => (
                        <li key={status} aria-current={status === result.status ? "step" : undefined}
                          className={`border-l-2 px-2 py-1 sm:border-l-0 sm:border-t-2 ${
                            status === result.status ? "border-[var(--accent)] font-semibold text-[var(--accent)]"
                              : "sp-muted border-[var(--line)]"
                          }`}>
                          {statusLabel(status)}
                        </li>
                      ))}
                    </ol>
                    <p className="sp-muted text-sm">Typical order stages. Only the current status is recorded here.</p>
                  </section>
                )}
              </div>
              <aside className="space-y-4" aria-label="Order summary and support">
                <section className={commerceCard}>
                  <h2 className="text-lg font-semibold">Order summary</h2>
                  <p className="sp-muted text-sm">{result.items.length} {result.items.length === 1 ? "line item" : "line items"}</p>
                  <p className="border-t border-[var(--line)] pt-2 font-semibold tabular-nums">Order total: {formatMoney(result.total, result.currency ?? "INR")}</p>
                </section>
                <OrderPaymentPanel
                  initialOrder={result}
                  initialPayments={paymentsResult?.items ?? []}
                  initialPaymentsError={paymentsResult === null}
                />
                <OrderLifecyclePanel
                  initialOrder={result}
                  initialLifecycle={lifecycleResult}
                  initialLifecycleError={lifecycleResult === null}
                />
                <section className={commerceCard}>
                  <h2 className="text-lg font-semibold">Need help?</h2>
                  <p className="sp-muted text-sm">Contact support about this order.</p>
                  <Link href={`/tickets/new?order=${result.id}`} prefetch={false} className="sp-button">
                    Create a support ticket
                  </Link>
                </section>
              </aside>
            </div>
          </>
        )}
      </main>
    </CustomerPage>
  );
}
