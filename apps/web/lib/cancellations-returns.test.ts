import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), refresh: vi.fn() }),
}));

import { OrderLifecyclePanel } from "@/app/components/purchase/order-lifecycle-panel";
import { OrderReturnDisposition } from "@/app/dashboard/orders/[id]/order-return-disposition";
import {
  cancelCustomerOrder,
  createOrderCancelPayload,
  createOrderReturnPayload,
  disposeAdminReturn,
  getOrderLifecycle,
  isOrderCancellable,
  isOrderReturnable,
  requestCustomerReturn,
  validateOptionalCancelReason,
  validateRequiredReturnReason,
  type OrderLifecycle,
  type OrderSummary,
} from "./commerce";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const baseOrder: OrderSummary = {
  id: "11111111-1111-4111-8111-111111111111",
  customer_id: "22222222-2222-4222-8222-222222222222",
  status: "confirmed",
  total: "500.00",
  currency: "INR",
  created_at: "2026-12-10T10:00:00Z",
};

describe("cancellation and return eligibility & validation", () => {
  it("allows cancellation only for pending and confirmed orders", () => {
    expect(isOrderCancellable("pending")).toBe(true);
    expect(isOrderCancellable("confirmed")).toBe(true);
    for (const status of ["processing", "shipped", "delivered", "cancelled", "refunded"]) {
      expect(isOrderCancellable(status)).toBe(false);
    }
  });

  it("allows return only for delivered orders without requested/approved/completed returns", () => {
    expect(isOrderReturnable("delivered", [])).toBe(true);
    expect(isOrderReturnable("confirmed", [])).toBe(false);
    expect(
      isOrderReturnable("delivered", [
        {
          id: "ret-1",
          order_id: baseOrder.id,
          customer_id: baseOrder.customer_id,
          reason: "Damaged",
          status: "requested",
          inventory_disposition: "pending_inspection",
          created_at: "2026-12-10T11:00:00Z",
          updated_at: "2026-12-10T11:00:00Z",
        },
      ]),
    ).toBe(false);
    expect(
      isOrderReturnable("delivered", [
        {
          id: "ret-rejected",
          order_id: baseOrder.id,
          customer_id: baseOrder.customer_id,
          reason: "First",
          status: "rejected",
          inventory_disposition: "pending_inspection",
          created_at: "2026-12-10T11:00:00Z",
          updated_at: "2026-12-10T11:00:00Z",
        },
      ]),
    ).toBe(true);
  });

  it("validates cancellation and return reasons", () => {
    expect(validateOptionalCancelReason("")).toBeNull();
    expect(validateOptionalCancelReason("a".repeat(501))).toMatch(/500 bytes/);
    expect(validateRequiredReturnReason("   ")).toMatch(/Enter a return reason/);
    expect(validateRequiredReturnReason("a".repeat(1001))).toMatch(/1,000 characters/);
    expect(validateRequiredReturnReason("Defective item")).toBeNull();
  });

  it("preserves client_request_id and payload on uncertain-response retries", () => {
    const firstCancel = createOrderCancelPayload("Changed mind", null);
    const retryCancel = createOrderCancelPayload("Different text", firstCancel);
    expect(retryCancel).toBe(firstCancel);
    const freshCancel = createOrderCancelPayload("Changed mind", null);
    expect(freshCancel.client_request_id).not.toBe(firstCancel.client_request_id);

    const firstReturn = createOrderReturnPayload("Broken seal", null);
    const retryReturn = createOrderReturnPayload("Other", firstReturn);
    expect(retryReturn).toBe(firstReturn);
  });
});

describe("cancellation, return, lifecycle, and disposition API contracts", () => {
  it("calls POST /orders/{id}/cancel, POST /orders/{id}/returns, GET /orders/{id}/lifecycle, and POST /admin/returns/{id}/disposition", async () => {
    const fetchMock = vi.fn().mockImplementation(() => Response.json({ ok: true }));
    vi.stubGlobal("fetch", fetchMock);

    await cancelCustomerOrder("tok", baseOrder.id, { client_request_id: "c-1", reason: "No longer needed" });
    expect(new URL(fetchMock.mock.calls[0][0]).pathname).toBe(`/orders/${baseOrder.id}/cancel`);
    expect(fetchMock.mock.calls[0][1].method).toBe("POST");
    expect(fetchMock.mock.calls[0][1].cache).toBe("no-store");

    await requestCustomerReturn("tok", baseOrder.id, { client_request_id: "r-1", reason: "Wrong size" });
    expect(new URL(fetchMock.mock.calls[1][0]).pathname).toBe(`/orders/${baseOrder.id}/returns`);
    expect(fetchMock.mock.calls[1][1].method).toBe("POST");

    await getOrderLifecycle("tok", baseOrder.id, true, undefined, true);
    expect(new URL(fetchMock.mock.calls[2][0]).pathname).toBe(`/orders/${baseOrder.id}/lifecycle`);
    expect(new URL(fetchMock.mock.calls[2][0]).searchParams.get("customer_view")).toBe("true");

    await disposeAdminReturn("adm-tok", "ret-1", "restocked");
    expect(new URL(fetchMock.mock.calls[3][0]).pathname).toBe("/admin/returns/ret-1/disposition");
    expect(JSON.parse(fetchMock.mock.calls[3][1].body)).toEqual({ disposition: "restocked" });
  });
});

describe("OrderLifecyclePanel and OrderReturnDisposition rendering", () => {
  it("renders Cancel Order for confirmed, Request Return for delivered, and independent approval vs settlement", () => {
    const cancelHtml = renderToStaticMarkup(
      React.createElement(OrderLifecyclePanel, {
        initialOrder: baseOrder,
        initialLifecycle: null,
      }),
    );
    expect(cancelHtml).toContain("Cancel Order");
    expect(cancelHtml).not.toContain("Request Return");
    expect(cancelHtml).toContain("Simulated commerce environment");

    const deliveredLifecycle: OrderLifecycle = {
      order_id: baseOrder.id,
      cancellation: null,
      returns: [
        {
          id: "ret-1111-2222",
          order_id: baseOrder.id,
          customer_id: baseOrder.customer_id,
          reason: "Cracked casing",
          status: "requested",
          inventory_disposition: "pending_inspection",
          created_at: "2026-12-10T12:00:00Z",
          updated_at: "2026-12-10T12:00:00Z",
        },
      ],
      refund_decisions: [
        {
          id: "dec-1",
          order_id: baseOrder.id,
          currency: "USD",
          calculated_amount: "75.00",
          reserved_amount: "0.00",
          disposition: "pending_review",
          reason: "above_limit",
          settlement: "not_settled",
          decided_at: "2026-12-10T12:00:00Z",
        },
      ],
    };

    const returnHtml = renderToStaticMarkup(
      React.createElement(OrderLifecyclePanel, {
        initialOrder: { ...baseOrder, status: "delivered", currency: "USD", total: "75.00" },
        initialLifecycle: deliveredLifecycle,
      }),
    );
    expect(returnHtml).not.toContain("Request Return");
    expect(returnHtml).toContain("USD 75.00");
    expect(returnHtml).toContain("Approval: Pending review");
    expect(returnHtml).toContain("Settlement: Not settled");
  });

  it("shows admin disposition buttons only when pending_inspection and hides them once finalized", () => {
    const pendingLifecycle: OrderLifecycle = {
      order_id: baseOrder.id,
      cancellation: null,
      returns: [
        {
          id: "ret-1",
          order_id: baseOrder.id,
          customer_id: baseOrder.customer_id,
          reason: "Wrong color",
          status: "completed",
          inventory_disposition: "pending_inspection",
          created_at: "2026-12-10T12:00:00Z",
          updated_at: "2026-12-10T12:00:00Z",
        },
      ],
      refund_decisions: [],
    };
    const pendingHtml = renderToStaticMarkup(
      React.createElement(OrderReturnDisposition, {
        accountId: "admin-1",
        orderId: baseOrder.id,
        initialLifecycle: pendingLifecycle,
      }),
    );
    expect(pendingHtml).toContain("Mark Restocked");
    expect(pendingHtml).toContain("Mark Damaged / Discarded");

    const finalizedHtml = renderToStaticMarkup(
      React.createElement(OrderReturnDisposition, {
        accountId: "admin-1",
        orderId: baseOrder.id,
        initialLifecycle: {
          ...pendingLifecycle,
          returns: [
            {
              ...pendingLifecycle.returns[0],
              inventory_disposition: "restocked",
              restocked_at: "2026-12-10T13:00:00Z",
            },
          ],
        },
      }),
    );
    expect(finalizedHtml).not.toContain("Mark Restocked");
    expect(finalizedHtml).not.toContain("Mark Damaged / Discarded");
  });
});
