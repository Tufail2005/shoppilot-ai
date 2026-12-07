import Link from "next/link";

import { Pagination, StatusBadge, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import { assignmentLabel, listAdminTickets } from "@/lib/admin-tickets";
import { pageHref, parseOffset, statusLabel, ticketFilters, ticketPriorities, ticketStatuses } from "@/lib/commerce";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../notice";
import { WorkspaceRefresh } from "../refresh";

const path = "/dashboard/tickets";

export default async function AdminTicketsPage({ searchParams }: PageProps<"/dashboard/tickets">) {
  const params = await searchParams;
  const offset = parseOffset(params.offset);
  const filters = ticketFilters(params);
  const href = pageHref(path, offset, "offset", filters);
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;

  const result = await listAdminTickets(access.token, offset, filters).catch((error: unknown) => ({ error }));
  if ("error" in result && adminReadDenied(result.error, href)) return <AdminAccessNotice kind="denied" />;

  return (
    <main className={commerceMain}>
      <header>
        <h1>Administrator tickets</h1>
        <p className="sp-muted">Review customer support requests and current assignments.</p>
      </header>
      <form key={pageHref(path, 0, "offset", filters)} action={path} aria-label="Ticket filters"
        className={`${commerceCard} flex flex-wrap items-end gap-3`}>
        <label className="grid gap-1 text-sm">Related order ID
          <input className="sp-input w-full" name="order_id" defaultValue={filters.order_id ?? ""}
            placeholder="Exact order ID" maxLength={36} pattern="[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}" />
        </label>
        <label className="grid gap-1 text-sm">Status
          <select className="sp-input" name="status" defaultValue={filters.status ?? ""}>
            <option value="">All statuses</option>
            {ticketStatuses.map((value) => <option key={value} value={value}>{statusLabel(value)}</option>)}
          </select>
        </label>
        <label className="grid gap-1 text-sm">Priority
          <select className="sp-input" name="priority" defaultValue={filters.priority ?? ""}>
            <option value="">All priorities</option>
            {ticketPriorities.map((value) => <option key={value} value={value}>{statusLabel(value)}</option>)}
          </select>
        </label>
        <button className="sp-button sp-primary" type="submit">Apply filters</button>
        {Object.values(filters).some(Boolean) && <Link className="sp-button" href={path} prefetch={false}>Clear</Link>}
      </form>
      <WorkspaceRefresh resource="the ticket list" hasSnapshot={!("error" in result)}>
        {"error" in result ? <AdminReadFailure resource="tickets" href={href} /> : (
          <section className="sp-card !p-0">
            {result.total === 0 ? <p className="p-4">No tickets found.</p> : result.items.length > 0 && (
              <div className="overflow-x-auto" role="region" aria-label="Ticket results" tabIndex={0}>
                <table className="sp-table min-w-[46rem]">
                  <thead><tr>
                    {["Ticket", "Customer", "Priority", "Status", "Assignment", "Updated", "Actions"].map((label) =>
                      <th key={label} scope="col">{label}</th>)}
                  </tr></thead>
                  <tbody>{result.items.map((ticket) => (
                    <tr key={ticket.id}>
                      <td>
                        <Link href={`${path}/${ticket.id}`} prefetch={false} className="font-semibold text-[var(--accent)] hover:underline">
                          {ticket.subject}
                        </Link>
                        <span className="sp-muted block text-xs">{ticket.id}</span>
                      </td>
                      <td>{ticket.customer_label?.display_name || ticket.customer_id}</td>
                      <td><StatusBadge value={ticket.priority} /></td>
                      <td><StatusBadge value={ticket.status} /></td>
                      <td>{assignmentLabel(ticket.assigned_to_type, ticket.assigned_admin_id, access.me.id)}</td>
                      <td><Timestamp value={ticket.updated_at} /></td>
                      <td className="whitespace-nowrap"><Link href={`${path}/${ticket.id}`} prefetch={false} className="sp-button" aria-label={`View ${ticket.subject}`}>View</Link></td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
            )}
            <Pagination page={result} path={path} filters={filters} />
            {result.total === 0 && offset > 0 && <div className="p-4"><Link href={pageHref(path, 0, "offset", filters)}
              prefetch={false} className="sp-button">First page</Link></div>}
          </section>
        )}
      </WorkspaceRefresh>
    </main>
  );
}
