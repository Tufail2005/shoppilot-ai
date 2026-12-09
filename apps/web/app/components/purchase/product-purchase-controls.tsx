"use client";

import { Minus, Plus, ShoppingCart, Zap } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useState } from "react";

import { ApiError, type Me, type Product } from "@/lib/api";
import { addToCart, getCart, multiplyDecimalString, notifyCartUpdated } from "@/lib/cart";
import { formatMoney } from "@/lib/currency";
import { createClient } from "@/lib/supabase/browser";
import { OrderConfirmation, type OrderSummaryItem } from "./order-confirmation";

export function ProductPurchaseControls({
  product,
  me,
  compact = false,
}: {
  product: Product;
  me: Me | null;
  compact?: boolean;
}) {
  const router = useRouter();
  const pathname = usePathname();
  const [quantity, setQuantity] = useState(1);
  const [adding, setAdding] = useState(false);
  const [success, setSuccess] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [confirmItem, setConfirmItem] = useState<OrderSummaryItem | null>(null);

  if (me?.role === "admin") {
    return null;
  }

  const outOfStock = product.stock <= 0;
  const maxQty = Math.max(1, product.stock);
  const currency = product.currency ?? "INR";
  const selectedSubtotal = multiplyDecimalString(product.price, quantity);

  function clampQuantity(next: number): number {
    if (!Number.isFinite(next) || next < 1) return 1;
    return Math.min(Math.floor(next), maxQty);
  }

  function redirectToLogin() {
    const target = pathname || `/products/${product.id}`;
    router.push(`/login?redirectTo=${encodeURIComponent(target)}`);
  }

  async function handleAddToCart() {
    if (outOfStock || adding) return;
    if (!me) {
      redirectToLogin();
      return;
    }

    setAdding(true);
    setSuccess(null);
    setError(null);

    try {
      const {
        data: { session },
      } = await createClient().auth.getSession();

      if (!session?.access_token) {
        redirectToLogin();
        return;
      }

      await addToCart(session.access_token, product.id, quantity);
      const updatedCart = await getCart(session.access_token, true).catch(() => null);
      notifyCartUpdated(updatedCart?.item_count);
      setSuccess(`Added ${quantity} ${quantity === 1 ? "item" : "items"} to cart.`);
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        redirectToLogin();
        return;
      }
      setError(
        err instanceof ApiError && err.detail
          ? err.detail
          : "Could not add this product to your cart.",
      );
    } finally {
      setAdding(false);
    }
  }

  function handleBuyNow() {
    if (outOfStock) return;
    if (!me) {
      redirectToLogin();
      return;
    }
    setError(null);
    setSuccess(null);
    setConfirmItem({
      product_id: product.id,
      product_sku: product.sku,
      product_name: product.name,
      quantity,
      unit_price: product.price,
      currency,
      available_stock: product.stock,
      subtotal: selectedSubtotal,
    });
  }

  return (
    <div className={compact ? "space-y-2 pt-2" : "space-y-3 border-t border-[var(--line)] pt-4"}>
      {!compact && (
        <div className="flex flex-wrap items-center gap-3">
          <label htmlFor={`qty-${product.id}`} className="text-sm font-medium">
            Quantity
          </label>
          <div className="inline-flex items-center rounded-lg border border-[var(--line)] bg-[var(--surface)]">
            <button
              type="button"
              aria-label="Decrease quantity"
              className="grid size-9 place-items-center disabled:opacity-40"
              disabled={outOfStock || quantity <= 1 || adding}
              onClick={() => setQuantity((q) => clampQuantity(q - 1))}
            >
              <Minus size={14} aria-hidden />
            </button>
            <input
              id={`qty-${product.id}`}
              type="number"
              min={1}
              max={maxQty}
              value={quantity}
              disabled={outOfStock || adding}
              onChange={(e) => setQuantity(clampQuantity(Number(e.target.value)))}
              className="w-14 border-x border-[var(--line)] bg-transparent py-1.5 text-center text-sm tabular-nums focus:outline-none disabled:opacity-40"
            />
            <button
              type="button"
              aria-label="Increase quantity"
              className="grid size-9 place-items-center disabled:opacity-40"
              disabled={outOfStock || quantity >= maxQty || adding}
              onClick={() => setQuantity((q) => clampQuantity(q + 1))}
            >
              <Plus size={14} aria-hidden />
            </button>
          </div>
          <span className="sp-muted text-xs">
            {outOfStock ? "Out of stock" : `${product.stock} available`}
          </span>
        </div>
      )}

      {!compact && (
        <p className="text-sm font-medium tabular-nums" data-testid="selected-subtotal">
          Subtotal ({quantity} {quantity === 1 ? "unit" : "units"}):{" "}
          <span className="font-semibold">{formatMoney(selectedSubtotal, currency)}</span>
        </p>
      )}

      <div className="flex flex-wrap gap-2">
        <button
          type="button"
          className="sp-button"
          disabled={outOfStock || adding}
          onClick={handleAddToCart}
        >
          <ShoppingCart size={16} aria-hidden />
          {adding ? "Adding..." : "Add to Cart"}
        </button>
        <button
          type="button"
          className="sp-primary"
          disabled={outOfStock || adding}
          onClick={handleBuyNow}
        >
          <Zap size={16} aria-hidden />
          Buy Now
        </button>
      </div>

      {outOfStock && compact && (
        <p className="text-xs font-medium text-red-700">Out of stock</p>
      )}

      {success && (
        <p role="status" className="text-sm text-emerald-700">
          {success}{" "}
          <Link href="/cart" prefetch={false} className="font-semibold underline">
            View cart
          </Link>
        </p>
      )}

      {error && (
        <p role="alert" className="text-sm text-red-700">
          {error}
        </p>
      )}

      {confirmItem && (
        <OrderConfirmation
          mode="buy_now"
          initialItems={[confirmItem]}
          initialTotal={confirmItem.subtotal}
          onCancel={() => setConfirmItem(null)}
        />
      )}
    </div>
  );
}
