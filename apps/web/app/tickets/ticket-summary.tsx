import Link from "next/link";
import { StatusBadge, Timestamp } from "@/app/components/commerce";
import type { Ticket } from "@/lib/commerce";

export function TicketSummary({ ticket }: { ticket: Ticket }) {
  return (
    <dl className="grid gap-x-6 gap-y-3 text-sm sm:grid-cols-2 lg:grid-cols-3 [&_dt]:mb-1 [&_dt]:text-xs [&_dt]:font-medium [&_dt]:text-[var(--muted)]">
      <div><dt>Status</dt><dd><StatusBadge value={ticket.status} /></dd></div>
      <div><dt>Priority</dt><dd><StatusBadge value={ticket.priority} /></dd></div>
      <div><dt>Assignment</dt>
        <dd>{ticket.assigned_to_type === "ai" ? "Assigned to AI" : "Assigned to administrator"}</dd>
      </div>
      {ticket.order_id && (
        <div><dt>Related order</dt>
          <dd><Link href={`/orders/${ticket.order_id}`} prefetch={false} className="break-all text-[var(--accent)] hover:underline">
            {ticket.order_id}
          </Link></dd>
        </div>
      )}
      <div><dt>Created</dt><dd><Timestamp value={ticket.created_at} /></dd></div>
      <div><dt>Updated</dt><dd><Timestamp value={ticket.updated_at} /></dd></div>
    </dl>
  );
}
