import { afterEach, expect, it, vi } from "vitest";
import { createTicket, getOrder, getTicket, listOrders, listTicketMessages, listTickets, parseOffset, prepareTicketAttempt, uuidParam, validateTicketFields } from "./commerce";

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
