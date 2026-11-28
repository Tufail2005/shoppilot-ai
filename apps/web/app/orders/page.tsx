import Link from "next/link";

import { CommerceFailure, Pagination, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { listOrders, pageHref, parseOffset, statusLabel } from "@/lib/commerce";
import { requireCustomer } from "@/lib/customer-session";

export default async function OrdersPage({ searchParams }: PageProps<"/orders">) {
  const offset = parseOffset((await searchParams).offset);
  const href = pageHref("/orders", offset);
  const access = await requireCustomer(href);
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;

  const result = await listOrders(access.token, offset).catch((error: unknown) => ({ error }));
  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <h1 className="text-3xl font-semibold">My orders</h1>
        {"error" in result ? <CommerceFailure error={result.error} href={href} resource="orders" />
          : result.total === 0 ? <p>You have no orders yet.</p> : (
            <>
              <ul className="grid gap-4 sm:grid-cols-2">
                {result.items.map((order) => (
                  <li key={order.id} className={commerceCard}>
                    <Link href={`/orders/${order.id}`} prefetch={false} className="break-all font-semibold underline">
                      Order {order.id}
                    </Link>
                    <p><span className="rounded-full bg-slate-100 px-2 py-1 text-sm">{statusLabel(order.status)}</span></p>
                    <p>Total: {order.total}</p>
                    <p>Placed: <Timestamp value={order.created_at} /></p>
                  </li>
                ))}
              </ul>
              <Pagination page={result} path="/orders" />
            </>
          )}
      </main>
    </CustomerPage>
  );
}
