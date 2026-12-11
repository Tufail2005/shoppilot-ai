import Link from "next/link";
import { notFound } from "next/navigation";
import { commerceCard, commerceMain, StatusBadge, Timestamp } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import { getAdminOrder, getOrderLifecycle, pageHref, uuidParam } from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../../notice";
import { WorkspaceRefresh } from "../../refresh";
import { OrderFulfilment } from "./order-fulfilment";
import { OrderReturnDisposition } from "./order-return-disposition";

export default async function AdministratorOrder({ params }: PageProps<"/dashboard/orders/[id]">) {
  const id = uuidParam((await params).id);
  const href = id ? `/dashboard/orders/${id}` : "/dashboard/orders";
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  if (!id) notFound();
  const [order, lifecycle] = await Promise.all([
    getAdminOrder(access.token, id).catch((error: unknown) => ({ error })),
    getOrderLifecycle(access.token, id, false, undefined, false).catch(() => null),
  ]);
  if ("error" in order && adminReadDenied(order.error, href, true)) return <AdminAccessNotice kind="denied" />;

  return (
    <main className={commerceMain}>
      <Link className="text-sm font-semibold text-[var(--accent)] hover:underline" href="/dashboard/orders" prefetch={false}>← All Orders</Link>
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div><h1>Order Details</h1><p className="sp-muted mt-1 text-sm wrap-anywhere">{id}</p></div>
        <Link className="sp-primary" href={pageHref("/dashboard/tickets", 0, "offset", { order_id: id })} prefetch={false}>View related tickets</Link>
      </header>
      <WorkspaceRefresh resource="the order" hasSnapshot={!("error" in order)}>
        {"error" in order ? <AdminReadFailure resource="the order" href={href} /> : (
          <div className="grid gap-4 lg:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
            <section className={commerceCard}>
              <h2 className="text-lg font-semibold">Order Items</h2>
              <p className="sp-muted text-sm">Historical unit prices and quantities. Product names are current catalog labels.</p>
              {order.items.length === 0 ? <p className="sp-muted text-sm">No recorded line items.</p> :
                <ul className="divide-y divide-[var(--line)]">
                  {order.items.map((item) => <li key={item.id} className="flex flex-wrap items-center justify-between gap-2 py-3 text-sm">
                    <div className="min-w-0"><p className="font-semibold wrap-anywhere">{item.product_name}</p>
                      <p className="sp-muted wrap-anywhere">{item.product_sku} · Qty {item.quantity} · Unit price {formatMoney(item.price, order.currency ?? "INR")}</p></div>
                    <p className="font-semibold tabular-nums">Line total {formatMoney(item.line_total, order.currency ?? "INR")}</p>
                  </li>)}
                </ul>}
            </section>
            <aside className="space-y-4">
              <section className={commerceCard}>
                <h2 className="text-lg font-semibold">Order Summary</h2>
                <dl className="space-y-2 text-sm">
                  <div className="flex flex-wrap justify-between gap-2"><dt>Current status</dt><dd><StatusBadge value={order.status} /></dd></div>
                  <div className="flex flex-wrap justify-between gap-2"><dt>Created</dt><dd><Timestamp value={order.created_at} /></dd></div>
                  <div className="flex justify-between gap-2 border-t border-[var(--line)] pt-2 font-semibold"><dt>Stored total</dt><dd className="tabular-nums">{formatMoney(order.total, order.currency ?? "INR")}</dd></div>
                </dl>
              </section>
              <OrderFulfilment accountId={access.me.id} orderId={order.id} initialStatus={order.status} />
              <OrderReturnDisposition accountId={access.me.id} orderId={order.id} initialLifecycle={lifecycle} />
              <section className={commerceCard}>
                <h2 className="text-lg font-semibold">Customer</h2>
                {order.customer_label?.display_name && <p className="font-semibold wrap-anywhere">{order.customer_label.display_name}</p>}
                <p className="sp-muted text-sm wrap-anywhere">Customer ID: {order.customer_id}</p>
              </section>
            </aside>
          </div>
        )}
      </WorkspaceRefresh>
    </main>
  );
}
