import Link from "next/link";

import { CommerceFailure, Pagination, StatusBadge, Timestamp, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { listTickets, pageHref, parseOffset, statusLabel, ticketFilters, ticketStatuses } from "@/lib/commerce";
import { requireCustomer } from "@/lib/customer-session";

export default async function TicketsPage({ searchParams }: PageProps<"/tickets">) {
  const query = await searchParams;
  const offset = parseOffset(query.offset);
  const { status } = ticketFilters(query);
  const filters = { status };
  const href = pageHref("/tickets", offset, undefined, filters);
  const access = await requireCustomer(href);
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;

  const result = await listTickets(access.token, offset, filters).catch((error: unknown) => ({ error }));
  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <header className="flex flex-wrap items-center justify-between gap-4">
          <div>
            <h1>My tickets</h1>
            <p className="sp-muted mt-1 text-sm">View conversations and updates on your support requests.</p>
          </div>
          <Link href="/tickets/new" prefetch={false} className="sp-primary">
            Create ticket
          </Link>
        </header>
        <section className="sp-card !p-0" aria-label="Support tickets">
          <nav aria-label="Ticket status" className="sp-actions border-b border-[var(--line)] p-2">
            {[undefined, ...ticketStatuses].map((value) => (
              <Link key={value ?? "all"} href={pageHref("/tickets", 0, undefined, { status: value })} prefetch={false}
                aria-current={status === value ? "page" : undefined}
                className={`border-b-2 px-2.5 py-2 text-sm font-medium ${
                  status === value ? "border-[var(--accent)] text-[var(--accent)]"
                    : "sp-muted border-transparent hover:text-[var(--accent)]"
                }`}>
                {value ? statusLabel(value) : "All"}
              </Link>
            ))}
          </nav>
          {"error" in result ? <CommerceFailure error={result.error} href={href} resource="tickets" />
            : result.total === 0 ? (
              <p className="sp-muted p-4 text-sm">{status ? "No tickets match this status." : "You have no tickets yet."}</p>
            ) : (
              <>
                <table className="sp-table">
                  <caption className="sr-only">Your support tickets</caption>
                  <thead><tr>
                    <th scope="col">Subject</th><th scope="col" className="hidden sm:table-cell">Created</th>
                    <th scope="col">Status</th><th scope="col" className="hidden lg:table-cell">Priority</th>
                  </tr></thead>
                  <tbody>{result.items.map((ticket) => (
                    <tr key={ticket.id}>
                      <td>
                        <Link href={`/tickets/${ticket.id}`} prefetch={false} className="font-semibold text-[var(--accent)] hover:underline">
                          {ticket.subject}
                        </Link>
                        <p className="sp-muted mt-1 text-xs">{ticket.id}</p>
                        <p className="sp-muted mt-1 text-xs sm:hidden"><Timestamp value={ticket.created_at} /></p>
                      </td>
                      <td className="hidden sm:table-cell"><Timestamp value={ticket.created_at} /></td>
                      <td><StatusBadge value={ticket.status} /></td>
                      <td className="hidden lg:table-cell"><StatusBadge value={ticket.priority} /></td>
                    </tr>
                  ))}</tbody>
                </table>
                <Pagination page={result} path="/tickets" filters={filters} />
              </>
            )}
        </section>
      </main>
    </CustomerPage>
  );
}
