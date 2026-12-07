import { StatusBadge, Timestamp } from "@/app/components/commerce";
import { assignmentLabel } from "@/lib/admin-tickets";
import { type Ticket } from "@/lib/commerce";

export function TicketFacts({ ticket, accountId }: { ticket: Ticket; accountId: string }) {
  return (
    <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
      <div><dt className="sp-muted">Ticket status</dt><dd><StatusBadge value={ticket.status} /></dd></div>
      <div><dt className="sp-muted">Priority</dt><dd><StatusBadge value={ticket.priority} /></dd></div>
      <div><dt className="font-semibold">Assignment</dt>
        <dd>{assignmentLabel(ticket.assigned_to_type, ticket.assigned_admin_id, accountId)}</dd>
      </div>
      <div><dt className="font-semibold">Updated</dt><dd><Timestamp value={ticket.updated_at} /></dd></div>
    </dl>
  );
}
