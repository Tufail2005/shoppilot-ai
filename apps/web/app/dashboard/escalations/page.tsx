import Link from "next/link";

import { StatusBadge, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import {
  escalationFilters, escalationQueueHref, escalationStatuses, escalationStatusLabel,
  escalationTypes, listEscalations, maxEscalationOffset,
} from "@/lib/admin-escalations";
import { statusLabel } from "@/lib/commerce";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../notice";
import { WorkspaceRefresh } from "../refresh";

export default async function EscalationQueue({ searchParams }: PageProps<"/dashboard/escalations">) {
  const filters = escalationFilters(await searchParams);
  const href = escalationQueueHref(filters);
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  const page = await listEscalations(access.token, filters).catch((error: unknown) => ({ error }));
  if ("error" in page && adminReadDenied(page.error, href)) return <AdminAccessNotice kind="denied" />;
  return (
    <main className={commerceMain}>
      <header>
        <h1>Escalations</h1>
        <p className="sp-muted">Review support requests that require a human decision.</p>
      </header>
      <form key={`${filters.status}:${filters.type}`} action="/dashboard/escalations" aria-label="Escalation filters"
        className={`${commerceCard} flex flex-wrap items-end gap-4`}>
        <label className="grid gap-1 text-sm">Status
          <select name="status" defaultValue={filters.status} className="sp-input">
            {escalationStatuses.map((status) => <option key={status} value={status}>{escalationStatusLabel(status)}</option>)}
          </select>
        </label>
        <label className="grid gap-1 text-sm">Escalation type
          <select name="type" defaultValue={filters.type ?? ""} className="sp-input">
            <option value="">All types</option>
            {escalationTypes.map((type) => <option key={type} value={type}>{statusLabel(type)}</option>)}
          </select>
        </label>
        <button className="sp-button sp-primary" type="submit">Apply filters</button>
      </form>
      <WorkspaceRefresh resource="the escalation queue" label="Refresh queue" hasSnapshot={!("error" in page)}>
      {"error" in page ? <AdminReadFailure href={href} resource="the escalation queue" /> : (
        <section className="sp-card !p-0">
          <div className="p-4 text-sm">
            <p className="font-semibold">{page.total} matching {page.total === 1 ? "escalation" : "escalations"}</p>
            {filters.status === "pending" && <p className="sp-muted">Pending records can be stale or invalid. Open a review to check current actions.</p>}
          </div>
          {page.items.length === 0 ? <p className="px-4 pb-4">{page.total ? "No escalations on this page." : "No escalations match these filters."}</p> : (
            <div className="overflow-x-auto" role="region" aria-label="Escalation results" tabIndex={0}>
              <table className="sp-table min-w-[50rem]">
                <thead><tr>{["Escalation", "Related ticket", "Review state", "Status", "Created", "Actions"].map((label) =>
                  <th key={label} scope="col">{label}</th>)}</tr></thead>
                <tbody>{page.items.map((item) => (
                  <tr key={item.id}>
                    <td>
                      <Link className="font-semibold text-[var(--accent)] hover:underline" href={`/dashboard/escalations/${item.id}`} prefetch={false}>
                        {statusLabel(item.type)} <span className="sp-muted block text-xs">{item.id}</span>
                      </Link>
                      {item.reason && <p className="sp-muted text-xs">{statusLabel(item.reason)}</p>}
                    </td>
                    <td>
                      {item.ticket_id ? (
                        <>
                          <Link className="block text-xs text-[var(--accent)] hover:underline" href={`/dashboard/tickets/${item.ticket_id}`} prefetch={false}>
                            Ticket {item.ticket_id}
                          </Link>
                          {item.ticket_status && <StatusBadge value={item.ticket_status} />}
                        </>
                      ) : item.order_id ? (
                        <>
                          <Link className="block text-xs text-[var(--accent)] hover:underline" href={`/dashboard/orders/${item.order_id}`} prefetch={false}>
                            Order {item.order_id}
                          </Link>
                          {item.source_type && <span className="sp-muted block text-xs">{statusLabel(item.source_type)}</span>}
                        </>
                      ) : (
                        <span className="sp-muted text-xs">Direct commerce</span>
                      )}
                    </td>
                    <td><span className="sp-badge" data-status={item.review_state === "stale" || item.review_state === "invalid" ? "failed" : item.review_state === "actionable" ? "open" : undefined}>{statusLabel(item.review_state)}</span></td>
                    <td><span className="sp-badge" data-status={item.status}>{escalationStatusLabel(item.status)}</span></td>
                    <td><Timestamp value={item.created_at} /></td>
                    <td><Link className="sp-button" href={`/dashboard/escalations/${item.id}`} prefetch={false} aria-label={`View escalation ${item.id}`}>View</Link></td>
                  </tr>
                ))}</tbody>
              </table>
            </div>
          )}
          <nav aria-label="Pagination" className="sp-actions border-t border-[var(--line)] px-4 py-3 text-sm">
            {page.offset > 0 && (
              <Link prefetch={false} className="sp-button" href={escalationQueueHref({
                ...filters, offset: Math.max(0, Math.min(page.offset - page.limit, Math.floor((page.total - 1) / page.limit) * page.limit)),
              })}>Previous</Link>
            )}
            {page.items.length > 0 && <span>{page.offset + 1}–{page.offset + page.items.length} of {page.total}</span>}
            {page.offset + page.limit < page.total && page.offset + page.limit <= maxEscalationOffset && (
              <Link prefetch={false} className="sp-button"
                href={escalationQueueHref({ ...filters, offset: page.offset + page.limit })}>Next</Link>
            )}
          </nav>
        </section>
      )}
      </WorkspaceRefresh>
    </main>
  );
}
