import Link from "next/link";

import { CommerceFailure, Pagination, StatusBadge, Timestamp, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { listOrders, orderFilters, orderStatuses, pageHref, parseOffset, statusLabel } from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { requireCustomer } from "@/lib/customer-session";

export default async function OrdersPage({ searchParams }: PageProps<"/orders">) {
  const query = await searchParams;
  const offset = parseOffset(query.offset);
  const filters = orderFilters(query);
  const href = pageHref("/orders", offset, undefined, filters);
  const access = await requireCustomer(href);
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;

  const invalidId = Boolean(query.order_id && !filters.order_id);
  const result = invalidId ? null : await listOrders(access.token, offset, undefined, {
    ...filters, include_item_summary: true,
  }).catch((error: unknown) => ({ error }));
  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <header className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1>My orders</h1>
            <p className="sp-muted mt-1 text-sm">View your purchases and check their status.</p>
          </div>
          <Link href="/chat" prefetch={false} className="sp-button">Ask for help</Link>
        </header>
        <section className="sp-card !p-0" aria-label="Orders">
          <form key={href} action="/orders" method="get" className="sp-actions border-b border-[var(--line)] p-3">
            <label className="min-w-0 flex-[1_1_15rem] text-sm font-medium">
              Exact order ID
              <input type="search" name="order_id" defaultValue={filters.order_id ??
                (typeof query.order_id === "string" ? query.order_id : "")}
                placeholder="Enter an order ID" maxLength={36}
                pattern="[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
                title="Enter the full order ID, including hyphens"
                aria-invalid={invalidId || undefined}
                className="sp-input mt-1 block w-full" />
            </label>
            <label className="min-w-0 flex-[1_1_9rem] text-sm font-medium sm:flex-none">
              Status
              <select name="status" defaultValue={filters.status ?? ""} className="sp-input mt-1 block w-full">
                <option value="">All statuses</option>
                {orderStatuses.map((status) => <option key={status} value={status}>{statusLabel(status)}</option>)}
              </select>
            </label>
            <div className="sp-actions self-end">
              <button type="submit" className="sp-primary">Filter orders</button>
              {(filters.order_id || filters.status || invalidId) &&
                <Link href="/orders" prefetch={false} className="sp-button">Clear filters</Link>}
            </div>
          </form>
          {!result ? <p role="alert" className="p-4 text-sm">Enter the full order ID, including hyphens.</p>
            : "error" in result ? <CommerceFailure error={result.error} href={href} resource="orders" />
            : result.total === 0 ? (
              <p className="sp-muted p-4 text-sm">{filters.status || filters.order_id
                ? "No orders match your filters." : "You have no orders yet."}</p>
            ) : (
              <>
                <table className="sp-table">
                  <caption className="sr-only">Your orders</caption>
                  <thead><tr>
                    <th scope="col">Order</th><th scope="col" className="hidden sm:table-cell">Placed</th>
                    <th scope="col">Status</th><th scope="col">Total</th>
                    <th scope="col" className="hidden lg:table-cell">Support</th>
                  </tr></thead>
                  <tbody>{result.items.map((order) => (
                    <tr key={order.id}>
                      <td>
                        <Link href={`/orders/${order.id}`} prefetch={false} className="font-semibold text-[var(--accent)] hover:underline">
                          Order {order.id}
                        </Link>
                        {order.item_summary?.first_product_name && (
                          <p className="sp-muted mt-1 text-xs">
                            {order.item_summary.first_product_name}
                            {order.item_summary.line_count > 1 && ` + ${order.item_summary.line_count - 1} more`}
                          </p>
                        )}
                        <p className="sp-muted mt-1 text-xs sm:hidden"><Timestamp value={order.created_at} /></p>
                      </td>
                      <td className="hidden sm:table-cell"><Timestamp value={order.created_at} /></td>
                      <td><StatusBadge value={order.status} /></td>
                      <td className="tabular-nums">{formatMoney(order.total, order.currency ?? "INR")}</td>
                      <td className="hidden lg:table-cell">
                        <Link href={`/chat?order=${order.id}`} prefetch={false}
                          aria-label={`Ask AI about order ${order.id}`} className="text-[var(--accent)] hover:underline">Ask AI</Link>
                      </td>
                    </tr>
                  ))}</tbody>
                </table>
                <Pagination page={result} path="/orders" filters={filters} />
              </>
            )}
        </section>
      </main>
    </CustomerPage>
  );
}
