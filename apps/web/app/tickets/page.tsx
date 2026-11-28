import Link from "next/link";

import { CommerceFailure, Pagination, commerceCard, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { listTickets, pageHref, parseOffset } from "@/lib/commerce";
import { requireCustomer } from "@/lib/customer-session";
import { TicketSummary } from "./ticket-summary";

export default async function TicketsPage({ searchParams }: PageProps<"/tickets">) {
  const offset = parseOffset((await searchParams).offset);
  const href = pageHref("/tickets", offset);
  const access = await requireCustomer(href);
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;

  const result = await listTickets(access.token, offset).catch((error: unknown) => ({ error }));
  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <header className="flex flex-wrap items-center justify-between gap-4">
          <h1 className="text-3xl font-semibold">My tickets</h1>
          <Link href="/tickets/new" prefetch={false} className="rounded-lg bg-slate-900 px-4 py-2 text-white">
            Create ticket
          </Link>
        </header>
        {"error" in result ? <CommerceFailure error={result.error} href={href} resource="tickets" />
          : result.total === 0 ? <p>You have no tickets yet.</p> : (
            <>
              <ul className="grid gap-4 sm:grid-cols-2">
                {result.items.map((ticket) => (
                  <li key={ticket.id} className={commerceCard}>
                    <Link href={`/tickets/${ticket.id}`} prefetch={false} className="break-words font-semibold underline">
                      {ticket.subject}
                    </Link>
                    <TicketSummary ticket={ticket} />
                  </li>
                ))}
              </ul>
              <Pagination page={result} path="/tickets" />
            </>
          )}
      </main>
    </CustomerPage>
  );
}
