import { afterEach, expect, it, vi } from "vitest";
import { advanceAdminOrderStatus, createTicket, getAdminOrder, getOrder, getTicket, listAdminOrders, listOrders, listTicketMessages, listTickets, nextFulfilmentAction, orderFilters, pageHref, parseOffset, prepareTicketAttempt, ticketFilters, uuidParam, validateTicketFields } from "./commerce";

afterEach(() => vi.unstubAllGlobals());

it("accepts only bounded, page-aligned offsets and single UUIDs", () => {
  expect(parseOffset("40")).toBe(40);
  for (const value of ["-20", "21", "20x", "20\n", "4000000000", ["20"]]) {
    expect(parseOffset(value)).toBe(0);
  }
  expect(uuidParam(["7ea40123-1234-1234-1234-123456789abc"])).toBeNull();
  expect(uuidParam("7EA40123-1234-1234-1234-123456789ABC")).toBe("7ea40123-1234-1234-1234-123456789abc");
});

it("requests customer-scoped commerce and preserves decimal strings", async () => {
  const fetch = vi.fn().mockImplementation(() => Response.json({ total: "1234567890.01" }));
  vi.stubGlobal("fetch", fetch);
  expect((await getOrder("token", "order")).total).toBe("1234567890.01");
  await listOrders("token", 20);
  expect(fetch.mock.calls[0][0]).toContain("/orders/order?customer_view=true");
  expect(fetch.mock.calls[1][0]).toContain("/orders?customer_view=true&limit=20&offset=20");
  expect(fetch.mock.calls[0][1].headers.get("authorization")).toBe("Bearer token");
});

it("scopes all ticket reads including the independently paged messages", async () => {
  const fetch = vi.fn().mockImplementation(() => Response.json({}));
  vi.stubGlobal("fetch", fetch);
  await listTickets("token", 0);
  await getTicket("token", "ticket");
  await listTicketMessages("token", "ticket", 20);
  expect(fetch.mock.calls.map(([url]) => new URL(url).pathname + new URL(url).search)).toEqual([
    "/tickets?customer_view=true&limit=20&offset=0", "/tickets/ticket?customer_view=true",
    "/tickets/ticket/messages?customer_view=true&limit=20&offset=20",
  ]);
});

it("keeps canonical filters on later pages and requests labels only for admin order reads", async () => {
  const fetch = vi.fn().mockImplementation(() => Response.json({}));
  vi.stubGlobal("fetch", fetch);
  const id = "7ea40123-1234-1234-1234-123456789abc";
  const filters = orderFilters({ status: "pending", order_id: id.toUpperCase(), customer_view: "false" });
  expect(filters).toEqual({ status: "pending", order_id: id });
  expect(ticketFilters({ status: "resolved", priority: ["high"], order_id: "bad" })).toEqual({
    status: "resolved", priority: undefined, order_id: undefined,
  });
  expect(pageHref("/orders", 20, "offset", filters)).toBe(`/orders?status=pending&order_id=${id}&offset=20`);
  await listOrders("customer", 0, undefined, { ...filters, include_item_summary: true });
  await listAdminOrders("admin", 0, filters);
  await getAdminOrder("admin", id);
  const [customer, admin, detail] = fetch.mock.calls.map(([url]) => new URL(url).searchParams);
  expect(customer.get("customer_view")).toBe("true");
  expect(customer.get("include_item_summary")).toBe("true");
  expect(customer.has("include_customer_label")).toBe(false);
  expect(admin.get("include_customer_label")).toBe("true");
  expect(admin.has("customer_view")).toBe(false);
  expect(detail.get("include_customer_label")).toBe("true");
});

it("freezes the normalized fields and keeps the same retry key and JSON payload", async () => {
  const fetch = vi.fn().mockImplementation(() => Response.json({ id: "ticket" }));
  vi.stubGlobal("fetch", fetch);
  const fields = { subject: "  Delayed shipment  ", description: "  ", order_id: null };
  const attempt = prepareTicketAttempt(fields, "key");
  fields.subject = "Different issue";
  expect(Object.isFrozen(attempt)).toBe(true);
  const signal = new AbortController().signal;
  await createTicket("token", attempt, signal);
  await createTicket("token", attempt, signal);
  expect(fetch.mock.calls[0][1].body).toBe(fetch.mock.calls[1][1].body);
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
    subject: "Delayed shipment", description: null, order_id: null, client_request_id: "key",
  });
  expect(validateTicketFields({ ...fields, subject: "  ab " })).toMatch(/3 to 200/);
  expect(validateTicketFields({ ...fields, description: "a".repeat(5001) })).toMatch(/5,000/);
});

it("exposes only the permitted next fulfilment action for each order status", () => {
  expect(nextFulfilmentAction("confirmed")?.label).toBe("Mark as Processing");
  expect(nextFulfilmentAction("confirmed")?.targetStatus).toBe("processing");
  expect(nextFulfilmentAction("processing")?.label).toBe("Mark as Shipped");
  expect(nextFulfilmentAction("processing")?.targetStatus).toBe("shipped");
  expect(nextFulfilmentAction("shipped")?.label).toBe("Mark as Delivered");
  expect(nextFulfilmentAction("shipped")?.targetStatus).toBe("delivered");

  for (const terminalOrUnpaid of ["pending", "delivered", "cancelled", "refunded", "unknown"]) {
    expect(nextFulfilmentAction(terminalOrUnpaid)).toBeNull();
  }
});

it("submits strict target status payload to POST /admin/orders/{id}/status", async () => {
  const fetch = vi.fn().mockImplementation(() => Response.json({ id: "order-1", status: "processing" }));
  vi.stubGlobal("fetch", fetch);
  const result = await advanceAdminOrderStatus("admin-token", "order-1", "processing");
  expect(result.status).toBe("processing");
  expect(new URL(fetch.mock.calls[0][0]).pathname).toBe("/admin/orders/order-1/status");
  expect(fetch.mock.calls[0][1].method).toBe("POST");
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ status: "processing" });
});
