import Link from "next/link";

import { Pagination, commerceCard, commerceMain } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import { listAdminTickets } from "@/lib/admin-tickets";
import { pageHref, parseOffset } from "@/lib/commerce";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../notice";
import { TicketFacts } from "./ticket-view";

const path = "/dashboard/tickets";

export default async function AdminTicketsPage({ searchParams }: PageProps<"/dashboard/tickets">) {
  const offset = parseOffset((await searchParams).offset);
  const href = pageHref(path, offset);
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;

  const result = await listAdminTickets(access.token, offset).catch((error: unknown) => ({ error }));
  if ("error" in result && adminReadDenied(result.error, href)) return <AdminAccessNotice kind="denied" />;

  return (
      <main className={commerceMain}>
        <h1 className="text-3xl font-semibold">Administrator tickets</h1>
        {"error" in result ? <AdminReadFailure resource="tickets" href={href} />
          : result.total === 0 ? <p>No tickets found.</p> : (
            <>
              <ul className="grid gap-4 sm:grid-cols-2">
                {result.items.map((ticket) => (
                  <li key={ticket.id} className={commerceCard}>
                    <Link href={`${path}/${ticket.id}`} prefetch={false} className="break-words font-semibold underline">
                      {ticket.subject}
                    </Link>
                    <TicketFacts ticket={ticket} accountId={access.me.id} />
                  </li>
                ))}
              </ul>
              <Pagination page={result} path={path} />
            </>
          )}
      </main>
  );
}
