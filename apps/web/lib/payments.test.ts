import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), refresh: vi.fn() }),
}));

import { OrderPaymentPanel } from "@/app/components/purchase/order-payment-panel";
import { ApiError } from "./api";
import {
  createPaymentAttemptPayload,
  formatCountdown,
  getRemainingExpiryMs,
  isOrderPayable,
  isUncertainPaymentError,
  listOrderPayments,
  simulateOrderPayment,
  type OrderSummary,
  type PaymentAttempt,
} from "./commerce";
import { formatMoney } from "./currency";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const baseOrder: OrderSummary = {
  id: "11111111-1111-4111-8111-111111111111",
  customer_id: "22222222-2222-4222-8222-222222222222",
  status: "pending",
  total: "790.00",
  currency: "INR",
  created_at: "2026-12-10T10:00:00Z",
  expires_at: "2026-12-10T10:30:00Z",
};

describe("payment request contracts and history", () => {
  it("submits strict simulated payment payload without forbidden fields", async () => {
    const fetchMock = vi.fn().mockImplementation(() =>
      Response.json({
        payment: {
          id: "pay-1",
          order_id: baseOrder.id,
          customer_id: baseOrder.customer_id,
          amount: "790.00",
          currency: "INR",
          status: "succeeded",
          failure_reason: null,
          client_request_id: "req-1",
          created_at: "2026-12-10T10:01:00Z",
        },
        order: { ...baseOrder, status: "confirmed" },
        replayed: false,
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const res = await simulateOrderPayment("tok", baseOrder.id, {
      outcome: "succeeded",
      client_request_id: "req-1",
    });

    expect(res.order.status).toBe("confirmed");
    expect(res.payment.status).toBe("succeeded");
    const [url, init] = fetchMock.mock.calls[0];
    expect(new URL(url).pathname).toBe(`/orders/${baseOrder.id}/payments`);
    expect(init.method).toBe("POST");
    expect(init.cache).toBe("no-store");
    expect(JSON.parse(init.body)).toEqual({
      outcome: "succeeded",
      client_request_id: "req-1",
    });
  });

  it("fetches payment attempt history from GET /orders/{id}/payments", async () => {
    const fetchMock = vi.fn().mockImplementation(() =>
      Response.json({ items: [] }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const history = await listOrderPayments("tok", baseOrder.id, undefined, true);
    expect(history.items).toEqual([]);
    expect(new URL(fetchMock.mock.calls[0][0]).pathname).toBe(`/orders/${baseOrder.id}/payments`);
    expect(fetchMock.mock.calls[0][1].headers.get("authorization")).toBe("Bearer tok");
  });

  it("throws ApiError with detail on HTTP 409 conflict/expiry", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockImplementation(() =>
        new Response(JSON.stringify({ detail: "Order has expired." }), {
          status: 409,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );

    await expect(
      simulateOrderPayment("tok", baseOrder.id, {
        outcome: "succeeded",
        client_request_id: "req-409",
      }),
    ).rejects.toMatchObject({
      name: "ApiError",
      status: 409,
      detail: "Order has expired.",
    });
  });
});

describe("payment eligibility and expiry countdown", () => {
  it("allows payment only for pending orders before expiry", () => {
    const beforeExpiry = Date.parse("2026-12-10T10:15:00Z");
    const atExpiry = Date.parse("2026-12-10T10:30:00Z");
    const afterExpiry = Date.parse("2026-12-10T10:30:01Z");

    expect(isOrderPayable("pending", baseOrder.expires_at, beforeExpiry)).toBe(true);
    expect(isOrderPayable("pending", baseOrder.expires_at, atExpiry)).toBe(false);
    expect(isOrderPayable("pending", baseOrder.expires_at, afterExpiry)).toBe(false);
    expect(isOrderPayable("pending", null, beforeExpiry)).toBe(true);

    for (const status of ["confirmed", "processing", "shipped", "delivered", "cancelled", "refunded"]) {
      expect(isOrderPayable(status, baseOrder.expires_at, beforeExpiry)).toBe(false);
    }
  });

  it("computes remaining ms and formats countdown cleanly", () => {
    const now = Date.parse("2026-12-10T10:00:00Z");
    expect(getRemainingExpiryMs(baseOrder.expires_at, now)).toBe(30 * 60 * 1000);
    expect(getRemainingExpiryMs(baseOrder.expires_at, Date.parse("2026-12-10T10:35:00Z"))).toBe(0);
    expect(getRemainingExpiryMs(null, now)).toBeNull();
    expect(getRemainingExpiryMs("not-a-date", now)).toBeNull();

    expect(formatCountdown(0)).toBe("00:00");
    expect(formatCountdown(5000)).toBe("00:05");
    expect(formatCountdown(29 * 60 * 1000 + 59 * 1000)).toBe("29:59");
    expect(formatCountdown(3661 * 1000)).toBe("1:01:01");
  });
});

describe("idempotency and uncertain-response recovery", () => {
  it("identifies network/5xx errors as uncertain and 4xx/abort as definite", () => {
    expect(isUncertainPaymentError(new TypeError("Failed to fetch"))).toBe(true);
    expect(isUncertainPaymentError(new ApiError(503, "Service Unavailable"))).toBe(true);
    expect(isUncertainPaymentError(new ApiError(409, "Order has expired."))).toBe(false);
    expect(isUncertainPaymentError(new DOMException("Aborted", "AbortError"))).toBe(false);
  });

  it("reuses exact client_request_id and payload on uncertain retry, and generates new IDs for intentional retries", () => {
    const uncertain = {
      outcome: "succeeded" as const,
      client_request_id: "fixed-id-1",
    };

    const retryPayload = createPaymentAttemptPayload("failed", uncertain);
    expect(retryPayload).toBe(uncertain);
    expect(retryPayload.client_request_id).toBe("fixed-id-1");

    const firstNew = createPaymentAttemptPayload("failed", null, "Simulated payment failure");
    const secondNew = createPaymentAttemptPayload("succeeded", null);
    expect(firstNew.client_request_id).not.toBe(secondNew.client_request_id);
    expect(firstNew.failure_reason).toBe("Simulated payment failure");
    expect(secondNew.failure_reason).toBeUndefined();
  });
});

describe("payment UI rendering and INR/USD formatting", () => {
  it("renders simulated payment controls only for pending orders and displays INR/USD history", () => {
    const payments: PaymentAttempt[] = [
      {
        id: "p-2",
        order_id: baseOrder.id,
        customer_id: baseOrder.customer_id,
        amount: "790.00",
        currency: "INR",
        status: "succeeded",
        failure_reason: null,
        client_request_id: "req-2",
        created_at: "2026-12-10T10:02:00Z",
      },
      {
        id: "p-1",
        order_id: baseOrder.id,
        customer_id: baseOrder.customer_id,
        amount: "59.50",
        currency: "USD",
        status: "failed",
        failure_reason: "Simulated payment failure",
        client_request_id: "req-1",
        created_at: "2026-12-10T10:01:00Z",
      },
    ];

    const pendingHtml = renderToStaticMarkup(
      React.createElement(OrderPaymentPanel, {
        initialOrder: baseOrder,
        initialPayments: payments,
        resumeHref: `/orders/${baseOrder.id}`,
      }),
    );
    expect(pendingHtml).toContain("Pay Now (Simulated)");
    expect(pendingHtml).toContain("Simulate Payment Failure");
    expect(pendingHtml).toContain("Resume payment from order details");
    expect(pendingHtml).toContain(formatMoney("790.00", "INR"));
    expect(pendingHtml).toContain(formatMoney("59.50", "USD"));
    expect(pendingHtml).toContain("Simulated payment failure");

    for (const nonPendingStatus of ["confirmed", "processing", "shipped", "delivered", "cancelled", "refunded"]) {
      const html = renderToStaticMarkup(
        React.createElement(OrderPaymentPanel, {
          initialOrder: { ...baseOrder, status: nonPendingStatus },
          initialPayments: payments,
        }),
      );
      expect(html).not.toContain("Pay Now (Simulated)");
      expect(html).not.toContain("Simulate Payment Failure");
    }
  });
});
