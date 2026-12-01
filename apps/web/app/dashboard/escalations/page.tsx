import Link from "next/link";

import { Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import {
  escalationFilters, escalationQueueHref, escalationStatuses, escalationStatusLabel,
  escalationTypes, listEscalations, maxEscalationOffset,
} from "@/lib/admin-escalations";
import { statusLabel } from "@/lib/commerce";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../notice";

export default async function EscalationQueue({ searchParams }: PageProps<"/dashboard/escalations">) {
  const filters = escalationFilters(await searchParams);
  const href = escalationQueueHref(filters);
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  const page = await listEscalations(access.token, filters).catch((error: unknown) => ({ error }));
  if ("error" in page && adminReadDenied(page.error, href)) return <AdminAccessNotice kind="denied" />;
  return (
    <main className={commerceMain}>
      <h1 className="text-3xl font-semibold">Escalations</h1>
      <form key={`${filters.status}:${filters.type}`} action="/dashboard/escalations" className={`${commerceCard} flex flex-wrap items-end gap-4`}>
        <label className="grid gap-1">Status
          <select name="status" defaultValue={filters.status} className="rounded border p-1">
            {escalationStatuses.map((status) => <option key={status} value={status}>{escalationStatusLabel(status)}</option>)}
          </select>
        </label>
        <label className="grid gap-1">Escalation type
          <select name="type" defaultValue={filters.type ?? ""} className="rounded border p-1">
            <option value="">All types</option>
            {escalationTypes.map((type) => <option key={type} value={type}>{statusLabel(type)}</option>)}
          </select>
        </label>
        <button className="rounded border px-3 py-1" type="submit">Apply filters</button>
        <Link href={href} prefetch={false} className="underline">Refresh queue</Link>
      </form>
      {"error" in page ? <AdminReadFailure href={href} resource="the escalation queue" /> : (
        <section className={commerceCard}>
          <p>{page.total} matching {page.total === 1 ? "escalation" : "escalations"}</p>
          {page.items.length === 0 ? <p>No escalations on this page.</p> : (
            <ul className="divide-y divide-slate-200">
              {page.items.map((item) => (
                <li className="space-y-1 py-3" key={item.id}>
                  <Link className="break-all underline" href={`/dashboard/escalations/${item.id}`} prefetch={false}>
                    {statusLabel(item.type)} · {item.id}
                  </Link>
                  <p>{escalationStatusLabel(item.status)} · {statusLabel(item.review_state)}</p>
                  <p>Ticket {statusLabel(item.ticket_status)} · <Timestamp value={item.created_at} /></p>
                  {item.reason && <p className="break-words">{statusLabel(item.reason)}</p>}
                </li>
              ))}
            </ul>
          )}
          <nav aria-label="Pagination" className="flex flex-wrap gap-4">
            {page.offset > 0 && (
              <Link prefetch={false} className="underline" href={escalationQueueHref({
                ...filters, offset: Math.max(0, Math.min(page.offset - page.limit, Math.floor((page.total - 1) / page.limit) * page.limit)),
              })}>Previous</Link>
            )}
            {page.offset + page.limit < page.total && page.offset + page.limit <= maxEscalationOffset && (
              <Link prefetch={false} className="underline"
                href={escalationQueueHref({ ...filters, offset: page.offset + page.limit })}>Next</Link>
            )}
          </nav>
        </section>
      )}
    </main>
  );
}
