import type { Metadata } from "next";
import Link from "next/link";

import { commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { ApiError } from "@/lib/api";
import { getCart } from "@/lib/cart";
import { requireCustomer } from "@/lib/customer-session";
import { CartClient } from "./cart-client";

export const metadata: Metadata = { title: "Shopping Cart" };

export default async function CartPage() {
  const access = await requireCustomer("/cart");
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;

  const result = await getCart(access.token, false).then(
    (cart) => ({ cart }),
    (error: unknown) => ({ error }),
  );

  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <header className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1>Shopping Cart</h1>
            <p className="sp-muted mt-1 text-sm">
              Review your selected products before confirming an order.
            </p>
          </div>
          <Link href="/products" prefetch={false} className="sp-button">
            Continue shopping
          </Link>
        </header>

        {"error" in result ? (
          <section className="sp-card" role="alert">
            <p className="font-semibold">Failed to load your cart.</p>
            <p className="sp-muted mt-1 text-sm">
              {result.error instanceof ApiError
                ? `HTTP ${result.error.status}. Please try again.`
                : "The API is unreachable."}
            </p>
            <Link href="/cart" prefetch={false} className="sp-button mt-4">
              Try again
            </Link>
          </section>
        ) : (
          <CartClient initialCart={result.cart} />
        )}
      </main>
    </CustomerPage>
  );
}
