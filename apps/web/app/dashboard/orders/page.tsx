import Link from "next/link";
import { Filter, PackageSearch } from "lucide-react";
import { commerceMain, Pagination, StatusBadge, Timestamp } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import { listAdminOrders, orderFilters, orderStatuses, pageHref, parseOffset, statusLabel, type OrderSummary } from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../notice";
import { WorkspaceRefresh } from "../refresh";

const path = "/dashboard/orders";

function OrderLink({ order }: { order: OrderSummary }) {
  return <Link href={`${path}/${order.id}`} prefetch={false} className="font-semibold text-[var(--accent)] underline-offset-4 hover:underline">
    View order<span className="sr-only"> {order.id}</span>
  </Link>;
}

export default async function AdministratorOrders({ searchParams }: PageProps<"/dashboard/orders">) {
  const params = await searchParams;
  const filters = orderFilters(params);
  const offset = parseOffset(params.offset);
  const href = pageHref(path, offset, "offset", filters);
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  const result = await listAdminOrders(access.token, offset, filters).catch((error: unknown) => ({ error }));
  if ("error" in result && adminReadDenied(result.error, href)) return <AdminAccessNotice kind="denied" />;

  return (
    <main className={commerceMain}>
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div><h1>All Orders</h1><p className="sp-muted mt-1 text-sm">Look up customer orders and open the linked support workspace.</p></div>
      </header>
      <form action={path} className="sp-card flex flex-wrap items-end gap-3">
        <label className="grid min-w-0 gap-1 text-sm sm:min-w-80">Exact order ID
          <input name="order_id" defaultValue={filters.order_id ?? ""} maxLength={36} minLength={36}
            pattern="[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}" placeholder="Enter order UUID" className="sp-input" />
        </label>
        <label className="grid gap-1 text-sm">Status
          <select name="status" defaultValue={filters.status ?? ""} className="sp-input">
            <option value="">All statuses</option>
            {orderStatuses.map((status) => <option key={status} value={status}>{statusLabel(status)}</option>)}
          </select>
        </label>
        <button className="sp-primary"><Filter size={16} aria-hidden />Apply filters</button>
        {(filters.status || filters.order_id) && <Link className="sp-button" href={path} prefetch={false}>Clear filters</Link>}
      </form>
      <WorkspaceRefresh resource="the orders" hasSnapshot={!("error" in result)}>
        {"error" in result ? <AdminReadFailure resource="orders" href={href} /> : (
          <section className="overflow-hidden rounded-xl border border-[var(--line)] bg-white" aria-label="Orders">
            {result.items.length === 0 ? (
              <div className="grid justify-items-center gap-2 p-8 text-center">
                <PackageSearch aria-hidden className="text-[var(--accent)]" />
                <h2 className="font-semibold">No orders on this page</h2>
                <p className="sp-muted text-sm">{result.total ? "Use pagination to return to a page with orders." : "Try changing the filters."}</p>
              </div>
            ) : <>
              <div className="hidden overflow-x-auto lg:block">
                <table className="sp-table">
                  <thead><tr>{["Order", "Customer", "Items", "Status", "Date", "Total", "Action"].map((label) =>
                    <th key={label} scope="col">{label}</th>)}</tr></thead>
                  <tbody>{result.items.map((order) => (
                    <tr key={order.id}>
                      <td className="max-w-48 font-medium">{order.id}</td>
                      <td className="max-w-44">{order.customer_label?.display_name || order.customer_id}</td>
                      <td>{order.item_summary?.first_product_name ?? "—"}
                        {order.item_summary && <div className="sp-muted text-xs">{order.item_summary.line_count} lines</div>}</td>
                      <td><StatusBadge value={order.status} /></td>
                      <td><Timestamp value={order.created_at} /></td>
                      <td className="tabular-nums">{formatMoney(order.total, order.currency ?? "INR")}</td>
                      <td><OrderLink order={order} /></td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
              <ul className="divide-y divide-[var(--line)] lg:hidden">
                {result.items.map((order) => <li key={order.id} className="grid gap-2 p-4 text-sm">
                  <div className="flex flex-wrap justify-between gap-2"><StatusBadge value={order.status} />
                    <span className="font-semibold tabular-nums">Total {formatMoney(order.total, order.currency ?? "INR")}</span></div>
                  <p className="font-semibold wrap-anywhere">{order.id}</p>
                  <p className="sp-muted wrap-anywhere">{order.customer_label?.display_name || order.customer_id}</p>
                  {order.item_summary?.first_product_name && <p>{order.item_summary.first_product_name} · {order.item_summary.line_count} lines</p>}
                  <Timestamp value={order.created_at} /><OrderLink order={order} />
                </li>)}
              </ul>
            </>}
            <Pagination page={result} path={path} filters={filters} />
          </section>
        )}
      </WorkspaceRefresh>
    </main>
  );
}
