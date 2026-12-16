import { afterEach, expect, it, vi } from "vitest";
import { listAdminTickets } from "@/lib/admin-tickets";
import { listTickets } from "@/lib/commerce";
import { completeNewTicketNavigation } from "./new-ticket-form";

afterEach(() => vi.unstubAllGlobals());

it("refreshes router cache after navigating to a newly created ticket", () => {
  const replace = vi.fn();
  const refresh = vi.fn();

  completeNewTicketNavigation({ replace, refresh }, "ticket-123");

  expect(replace).toHaveBeenCalledWith("/tickets/ticket-123");
  expect(refresh).toHaveBeenCalledTimes(1);
});

it("fetches customer and administrator ticket lists with cache: no-store", async () => {
  const fetchMock = vi.fn().mockImplementation(() => Response.json({ items: [], total: 0, limit: 20, offset: 0 }));
  vi.stubGlobal("fetch", fetchMock);

  await listTickets("customer-token", 0, { status: "open" });
  await listAdminTickets("admin-token", 0, { priority: "high" });

  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(fetchMock.mock.calls[0][1].cache).toBe("no-store");
  expect(fetchMock.mock.calls[1][1].cache).toBe("no-store");
  expect(String(fetchMock.mock.calls[0][0])).toContain("/tickets?customer_view=true&limit=20&offset=0&status=open");
  expect(String(fetchMock.mock.calls[1][0])).toContain("/tickets?priority=high&limit=20&include_customer_label=true");
});
