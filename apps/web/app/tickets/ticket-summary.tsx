import Link from "next/link";
import { Timestamp } from "@/app/components/commerce";
import { statusLabel, type Ticket } from "@/lib/commerce";

export function TicketSummary({ ticket }: { ticket: Ticket }) {
  return (
    <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
      <div><dt className="font-semibold">Status</dt><dd>{statusLabel(ticket.status)}</dd></div>
      <div><dt className="font-semibold">Priority</dt><dd>{statusLabel(ticket.priority)}</dd></div>
      <div><dt className="font-semibold">Assignment</dt>
        <dd>{ticket.assigned_to_type === "ai" ? "Assigned to AI" : "Assigned to administrator"}</dd>
      </div>
      {ticket.order_id && (
        <div><dt className="font-semibold">Related order</dt>
          <dd><Link href={`/orders/${ticket.order_id}`} prefetch={false} className="break-all underline">
            {ticket.order_id}
          </Link></dd>
        </div>
      )}
      <div><dt className="font-semibold">Created</dt><dd><Timestamp value={ticket.created_at} /></dd></div>
      <div><dt className="font-semibold">Updated</dt><dd><Timestamp value={ticket.updated_at} /></dd></div>
    </dl>
  );
}
