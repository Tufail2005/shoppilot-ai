"use client";

import { Minus, Package, Plus, ShoppingCart, Trash2, Zap } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { StatusBadge, Timestamp } from "@/app/components/commerce";
import { OrderConfirmation } from "@/app/components/purchase/order-confirmation";
import { OrderPaymentPanel } from "@/app/components/purchase/order-payment-panel";
import { ProductImage } from "@/app/components/products/product-image";
import { ApiError } from "@/lib/api";
import {
  getCart,
  notifyCartUpdated,
  removeCartItem,
  updateCartItem,
  type Cart,
  type CartItem,
} from "@/lib/cart";
import type { OrderSummary } from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { getProductImage } from "@/lib/products/images";
import { createClient } from "@/lib/supabase/browser";

export function CartClient({ initialCart }: { initialCart: Cart }) {
  const router = useRouter();
  const [cart, setCart] = useState<Cart>(initialCart);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [createdOrder, setCreatedOrder] = useState<OrderSummary | null>(null);

  async function refreshCart(token: string) {
    const fresh = await getCart(token, true);
    setCart(fresh);
    notifyCartUpdated(fresh.item_count);
  }

  async function handleQuantityChange(item: CartItem, nextQty: number) {
    if (nextQty < 1 || nextQty > item.available_stock || busyId) return;
    setBusyId(item.id);
    setError(null);
    setConfirming(false);

    try {
      const {
        data: { session },
      } = await createClient().auth.getSession();
      if (!session?.access_token) {
        router.push("/login?redirectTo=/cart");
        return;
      }
      await updateCartItem(session.access_token, item.id, nextQty);
      await refreshCart(session.access_token);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.push("/login?redirectTo=/cart");
        return;
      }
      setError(
        err instanceof ApiError && err.detail
          ? err.detail
          : "Could not update item quantity.",
      );
    } finally {
      setBusyId(null);
    }
  }

  async function handleRemove(item: CartItem) {
    if (busyId) return;
    setBusyId(item.id);
    setError(null);
    setConfirming(false);

    try {
      const {
        data: { session },
      } = await createClient().auth.getSession();
      if (!session?.access_token) {
        router.push("/login?redirectTo=/cart");
        return;
      }
      await removeCartItem(session.access_token, item.id);
      await refreshCart(session.access_token);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.push("/login?redirectTo=/cart");
        return;
      }
      setError(
        err instanceof ApiError && err.detail
          ? err.detail
          : "Could not remove item from cart.",
      );
    } finally {
      setBusyId(null);
    }
  }

  const hasUnavailableItems = cart.items.some(
    (item) => item.available_stock <= 0 || item.quantity > item.available_stock,
  );

  if (createdOrder) {
    return (
      <div className="space-y-4">
        <section className="sp-card space-y-2" aria-labelledby="checkout-order-created-heading">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <h2 id="checkout-order-created-heading" className="text-lg font-semibold">
                Order created
              </h2>
              <StatusBadge value={createdOrder.status} />
            </div>
            <Link href={`/orders/${createdOrder.id}`} prefetch={false} className="sp-button">
              View order details
            </Link>
          </div>
          <p className="sp-muted break-all text-sm">Order {createdOrder.id}</p>
          <p className="sp-muted text-sm">
            Placed: <Timestamp value={createdOrder.created_at} /> &middot; Authoritative total:{" "}
            <span className="font-semibold text-[var(--ink)] tabular-nums">
              {formatMoney(createdOrder.total, createdOrder.currency ?? "INR")}
            </span>
          </p>
        </section>

        <OrderPaymentPanel
          initialOrder={createdOrder}
          onOrderUpdated={setCreatedOrder}
          resumeHref={`/orders/${createdOrder.id}`}
        />
      </div>
    );
  }

  if (cart.items.length === 0) {
    return (
      <section className="sp-card text-center">
        <ShoppingCart className="mx-auto mb-3 text-[var(--accent)]" size={28} aria-hidden />
        <h2 className="text-lg font-semibold">Your cart is empty</h2>
        <p className="sp-muted mt-1 text-sm">
          Add products from the catalog to review and place an order.
        </p>
        <Link href="/products" prefetch={false} className="sp-primary mt-4 inline-flex">
          <Package size={16} aria-hidden /> Browse products
        </Link>
      </section>
    );
  }

  return (
    <div className="space-y-4">
      {error && (
        <div role="alert" className="rounded-lg border border-red-300 bg-red-50 p-3 text-sm text-red-900">
          {error}
        </div>
      )}

      <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,2fr)_minmax(0,1fr)]">
        <section className="sp-card divide-y divide-[var(--line)]" aria-label="Cart items">
          {cart.items.map((item) => {
            const isBusy = busyId === item.id;
            const outOfStock = item.available_stock <= 0;
            const exceedsStock = item.quantity > item.available_stock;

            return (
              <article
                key={item.id}
                className="flex flex-wrap items-start gap-4 py-4 first:pt-0 last:pb-0"
              >
                <div className="relative size-20 shrink-0 overflow-hidden rounded-lg bg-[var(--canvas)]">
                  <ProductImage
                    key={item.product_sku}
                    src={getProductImage(item.product_sku)}
                    alt={item.product_name}
                    sizes="80px"
                  />
                </div>

                <div className="min-w-0 flex-1 space-y-1">
                  <h2 className="text-base font-semibold [overflow-wrap:anywhere]">
                    <Link
                      href={`/products/${item.product_id}`}
                      prefetch={false}
                      className="hover:text-[var(--accent)] hover:underline"
                    >
                      {item.product_name}
                    </Link>
                  </h2>
                  <p className="sp-muted text-xs">SKU: {item.product_sku}</p>
                  <p className="text-sm tabular-nums">Unit price: {formatMoney(item.unit_price, item.currency ?? cart.currency ?? "INR")}</p>
                  <p
                    className={`text-xs ${
                      outOfStock || exceedsStock ? "font-medium text-red-700" : "sp-muted"
                    }`}
                  >
                    {outOfStock
                      ? "Out of stock"
                      : `${item.available_stock} in stock`}
                  </p>
                </div>

                <div className="flex flex-wrap items-center gap-3">
                  <div className="inline-flex items-center rounded-lg border border-[var(--line)] bg-[var(--surface)]">
                    <button
                      type="button"
                      aria-label={`Decrease quantity for ${item.product_name}`}
                      className="grid size-8 place-items-center disabled:opacity-40"
                      disabled={isBusy || item.quantity <= 1}
                      onClick={() => handleQuantityChange(item, item.quantity - 1)}
                    >
                      <Minus size={14} aria-hidden />
                    </button>
                    <span
                      aria-label={`Quantity for ${item.product_name}`}
                      className="min-w-10 px-2 text-center text-sm font-medium tabular-nums"
                    >
                      {item.quantity}
                    </span>
                    <button
                      type="button"
                      aria-label={`Increase quantity for ${item.product_name}`}
                      className="grid size-8 place-items-center disabled:opacity-40"
                      disabled={isBusy || item.quantity >= item.available_stock}
                      onClick={() => handleQuantityChange(item, item.quantity + 1)}
                    >
                      <Plus size={14} aria-hidden />
                    </button>
                  </div>

                  <div className="min-w-20 text-right">
                    <p className="sp-muted text-xs">Subtotal</p>
                    <p className="font-semibold tabular-nums">{formatMoney(item.subtotal, item.currency ?? cart.currency ?? "INR")}</p>
                  </div>

                  <button
                    type="button"
                    aria-label={`Remove ${item.product_name}`}
                    className="sp-button text-red-700"
                    disabled={isBusy}
                    onClick={() => handleRemove(item)}
                  >
                    <Trash2 size={15} aria-hidden />
                    Remove
                  </button>
                </div>
              </article>
            );
          })}
        </section>

        <aside className="sp-card space-y-4" aria-label="Cart summary">
          <h2 className="text-lg font-semibold">Cart summary</h2>
          <dl className="space-y-2 text-sm">
            <div className="flex items-center justify-between">
              <dt className="sp-muted">Selected items</dt>
              <dd className="tabular-nums">{cart.item_count}</dd>
            </div>
            <div className="flex items-center justify-between border-t border-[var(--line)] pt-2 text-base font-semibold">
              <dt>Total order amount</dt>
              <dd className="tabular-nums">{formatMoney(cart.total_amount, cart.currency ?? "INR")}</dd>
            </div>
          </dl>

          {hasUnavailableItems && (
            <p role="alert" className="text-xs font-medium text-red-700">
              Update or remove out-of-stock items before placing your order.
            </p>
          )}

          <button
            type="button"
            className="sp-primary w-full justify-center"
            disabled={hasUnavailableItems || busyId !== null}
            onClick={() => {
              setError(null);
              setConfirming(true);
            }}
          >
            <Zap size={16} aria-hidden />
            Buy Now
          </button>
        </aside>
      </div>

      {confirming && (
        <OrderConfirmation
          mode="cart"
          initialItems={cart.items.map((item) => ({
            product_id: item.product_id,
            product_sku: item.product_sku,
            product_name: item.product_name,
            quantity: item.quantity,
            unit_price: item.unit_price,
            available_stock: item.available_stock,
            subtotal: item.subtotal,
          }))}
          initialTotal={cart.total_amount}
          redirectOnCreate={false}
          onOrderCreated={(order) => {
            setConfirming(false);
            setCreatedOrder(order);
            setCart({ items: [], currency: order.currency, item_count: 0, total_amount: "0.00" });
          }}
          onCancel={() => setConfirming(false)}
        />
      )}
    </div>
  );
}
