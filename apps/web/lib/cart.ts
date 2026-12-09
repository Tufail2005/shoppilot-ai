import { ApiError, authenticatedJson, authenticatedRequest } from "./api";
import type { OrderDetail } from "./commerce";

export type CartItem = {
  id: string;
  product_id: string;
  product_sku: string;
  product_name: string;
  unit_price: string;
  currency?: string;
  quantity: number;
  available_stock: number;
  subtotal: string;
  created_at: string;
  updated_at: string;
};

export type Cart = {
  items: CartItem[];
  currency?: string;
  item_count: number;
  total_amount: string;
};

export type OrderCreateItemInput = {
  product_id: string;
  quantity: number;
  expected_price?: string;
};

export type OrderCreateInput = {
  mode: "cart" | "buy_now";
  items: OrderCreateItemInput[];
  client_request_id: string;
};

export type PriceChangedItem = {
  product_id: string;
  product_sku: string;
  product_name: string;
  quantity: number;
  unit_price: string;
  currency?: string;
  available_stock: number;
  subtotal: string;
};

export type PriceChangedPayload = {
  code: "PRICE_CHANGED";
  message: string;
  items: PriceChangedItem[];
  currency?: string;
  total: string;
};

export const CART_UPDATED_EVENT = "shoppilot:cart-updated";

export function notifyCartUpdated(itemCount?: number) {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent(CART_UPDATED_EVENT, { detail: { itemCount } }));
}

export function getCart(token: string, browser = typeof window !== "undefined"): Promise<Cart> {
  return authenticatedJson<Cart>("/cart", token, {}, browser);
}

export function addToCart(
  token: string,
  productId: string,
  quantity: number,
): Promise<CartItem> {
  return authenticatedJson<CartItem>(
    "/cart/items",
    token,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ product_id: productId, quantity }),
    },
    true,
    true,
  );
}

export function updateCartItem(
  token: string,
  itemId: string,
  quantity: number,
): Promise<CartItem> {
  return authenticatedJson<CartItem>(
    `/cart/items/${encodeURIComponent(itemId)}`,
    token,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ quantity }),
    },
    true,
    true,
  );
}

export async function removeCartItem(token: string, itemId: string): Promise<void> {
  const response = await authenticatedRequest(
    `/cart/items/${encodeURIComponent(itemId)}`,
    token,
    { method: "DELETE" },
    true,
  );
  if (!response.ok) {
    const body = response.status < 500 ? await response.json().catch(() => null) : null;
    throw new ApiError(
      response.status,
      typeof body?.detail === "string" ? body.detail : undefined,
      body?.detail,
    );
  }
}

export function createOrder(
  token: string,
  input: OrderCreateInput,
): Promise<OrderDetail> {
  return authenticatedJson<OrderDetail>(
    "/orders",
    token,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
    true,
    true,
  );
}

export function isPriceChangedPayload(value: unknown): value is PriceChangedPayload {
  return (
    Boolean(value) &&
    typeof value === "object" &&
    (value as { code?: unknown }).code === "PRICE_CHANGED" &&
    Array.isArray((value as { items?: unknown }).items) &&
    typeof (value as { total?: unknown }).total === "string"
  );
}

export function multiplyDecimalString(unitPrice: string, quantity: number): string {
  const match = /^(\d+)(?:\.(\d{1,2}))?$/.exec(unitPrice.trim());
  if (!match) return unitPrice;
  const whole = Number.parseInt(match[1], 10);
  const cents = Number.parseInt((match[2] ?? "").padEnd(2, "0"), 10);
  const totalCents = (whole * 100 + cents) * quantity;
  const dollars = Math.floor(totalCents / 100);
  const rem = String(totalCents % 100).padStart(2, "0");
  return `${dollars}.${rem}`;
}
