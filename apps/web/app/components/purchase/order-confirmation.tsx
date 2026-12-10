"use client";

import { useRouter } from "next/navigation";
import { useRef, useState } from "react";

import { ApiError } from "@/lib/api";
import {
  createOrder,
  isPriceChangedPayload,
  notifyCartUpdated,
  type PriceChangedItem,
} from "@/lib/cart";
import type { OrderDetail } from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
import { createClient } from "@/lib/supabase/browser";

export type OrderSummaryItem = PriceChangedItem;

export function OrderConfirmation({
  mode,
  initialItems,
  initialTotal,
  onCancel,
  onOrderCreated,
  redirectOnCreate = true,
}: {
  mode: "cart" | "buy_now";
  initialItems: OrderSummaryItem[];
  initialTotal: string;
  onCancel: () => void;
  onOrderCreated?: (order: OrderDetail) => void;
  redirectOnCreate?: boolean;
}) {
  const router = useRouter();
  const [items, setItems] = useState<OrderSummaryItem[]>(initialItems);
  const [total, setTotal] = useState<string>(initialTotal);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [priceChangedNotice, setPriceChangedNotice] = useState<string | null>(null);
  const requestIdRef = useRef<string>(crypto.randomUUID());
  const inFlightRef = useRef(false);

  async function handleConfirm() {
    if (inFlightRef.current) return;
    inFlightRef.current = true;
    setSubmitting(true);
    setError(null);
    setPriceChangedNotice(null);

    try {
      const {
        data: { session },
      } = await createClient().auth.getSession();

      if (!session?.access_token) {
        router.push("/login");
        return;
      }

      const order = await createOrder(session.access_token, {
        mode,
        items: items.map((item) => ({
          product_id: item.product_id,
          quantity: item.quantity,
          expected_price: item.unit_price,
        })),
        client_request_id: requestIdRef.current,
      });

      if (mode === "cart") {
        notifyCartUpdated(0);
      }
      onOrderCreated?.(order);
      if (redirectOnCreate) {
        router.push(`/orders/${order.id}`);
        router.refresh();
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        router.push("/login");
        return;
      }
      if (err instanceof ApiError && err.status === 409 && isPriceChangedPayload(err.payload)) {
        setItems(err.payload.items);
        setTotal(err.payload.total);
        requestIdRef.current = crypto.randomUUID();
        setPriceChangedNotice(err.payload.message);
        return;
      }
      setError(
        err instanceof ApiError && err.detail
          ? err.detail
          : "Could not place your order. Please try again.",
      );
    } finally {
      inFlightRef.current = false;
      setSubmitting(false);
    }
  }

  return (
    <section
      aria-labelledby="order-confirmation-heading"
      className="sp-card space-y-4 border-2 border-[var(--accent)]"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <h2 id="order-confirmation-heading" className="text-lg font-semibold">
            Order summary &amp; confirmation
          </h2>
          <p className="sp-muted text-sm">
            {mode === "buy_now"
              ? "Direct purchase for this item only. Your existing cart items will not be affected."
              : "Review your cart items before placing your order."}
          </p>
        </div>
        <button
          type="button"
          className="sp-button"
          onClick={onCancel}
          disabled={submitting}
        >
          Cancel
        </button>
      </div>

      {priceChangedNotice && (
        <div role="alert" className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-950">
          <p className="font-semibold">Price updated</p>
          <p>{priceChangedNotice}</p>
        </div>
      )}

      {error && (
        <div role="alert" className="rounded-lg border border-red-300 bg-red-50 p-3 text-sm text-red-900">
          {error}
        </div>
      )}

      <ul className="divide-y divide-[var(--line)]">
        {items.map((item) => (
          <li
            key={item.product_id}
            className="flex flex-wrap items-start justify-between gap-x-4 gap-y-1 py-2.5 text-sm"
          >
            <div className="min-w-0">
              <p className="font-semibold [overflow-wrap:anywhere]">{item.product_name}</p>
              <p className="sp-muted text-xs">
                SKU: {item.product_sku} &middot; Unit price: {formatMoney(item.unit_price, item.currency ?? "INR")} &middot; Qty: {item.quantity}
              </p>
            </div>
            <p className="font-semibold tabular-nums">{formatMoney(item.subtotal, item.currency ?? "INR")}</p>
          </li>
        ))}
      </ul>

      <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--line)] pt-3">
        <div>
          <p className="text-base font-semibold tabular-nums">Total order amount: {formatMoney(total, items[0]?.currency ?? "INR")}</p>
          <p className="sp-muted text-xs">
            Places an unpaid pending order and reserves inventory. No payment is collected here.
          </p>
        </div>
        <button
          type="button"
          className="sp-primary"
          onClick={handleConfirm}
          disabled={submitting || items.length === 0}
        >
          {submitting ? "Placing order..." : "Confirm order"}
        </button>
      </div>
    </section>
  );
}
