import Link from "next/link";
import { notFound } from "next/navigation";
import { ApiError } from "@/lib/api";

import { Pagination, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import { getAdminTicket, getAdminTicketOrder, getHandoffState, listAdminTicketMessages } from "@/lib/admin-tickets";
import { pageHref, parseOffset, statusLabel, uuidParam } from "@/lib/commerce";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../../notice";
import { TicketFacts } from "../ticket-view";
import { TicketActions } from "./ticket-actions";

const senderLabels = { customer: "Customer", ai: "AI", admin: "Administrator" };

export default async function AdminTicket({ params, searchParams }: PageProps<"/dashboard/tickets/[id]">) {
  const id = uuidParam((await params).id);
  const offset = parseOffset((await searchParams).messages);
  const path = id ? `/dashboard/tickets/${id}` : "/dashboard/tickets";
  const href = pageHref(path, offset, "messages");
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  if (!id) notFound();

  const state = await getHandoffState(access.token, id).catch((error: unknown) => ({ error }));
  if ("error" in state && adminReadDenied(state.error, href, true)) return <AdminAccessNotice kind="denied" />;
  const ticket = await getAdminTicket(access.token, id).catch((error: unknown) => ({ error }));
  if ("error" in ticket) {
    if (adminReadDenied(ticket.error, href, true)) return <AdminAccessNotice kind="denied" />;
    return <main className={commerceMain}><AdminReadFailure resource="this ticket" href={href} /></main>;
  }
  const [messages, order] = await Promise.all([
    listAdminTicketMessages(access.token, id, offset).catch((error: unknown) => ({ error })),
    ticket.order_id ? getAdminTicketOrder(access.token, ticket.order_id).catch((error: unknown) => ({ error })) : null,
  ]);
  if ("error" in messages && adminReadDenied(messages.error, href)) return <AdminAccessNotice kind="denied" />;
  if (order && "error" in order && adminReadDenied(order.error, href)) return <AdminAccessNotice kind="denied" />;
  const lastOffset = "error" in messages ? 0 : Math.max(0, Math.floor((messages.total - 1) / messages.limit) * messages.limit);

  return (
    <main className={commerceMain}>
      <Link href="/dashboard/tickets" prefetch={false} className="underline">Back to tickets</Link>
      <header className={commerceCard}>
        <h1 className="wrap-anywhere text-3xl font-semibold">{ticket.subject}</h1>
        <p className="break-all text-sm">Ticket {ticket.id}</p>
        <TicketFacts accountId={access.me.id} ticket={"error" in state ? ticket : {
          ...ticket, status: state.status, priority: state.priority,
          assigned_to_type: state.assignment.type, assigned_admin_id: state.assignment.admin_id,
        }} />
      </header>
      <section className={commerceCard}>
        <h2 className="text-xl font-semibold">Customer request</h2>
        <p className="whitespace-pre-wrap wrap-anywhere">{ticket.description ?? "No description provided."}</p>
        {ticket.order_id ? <p className="break-words">Related order <span className="break-all">{ticket.order_id}</span>
          {order && ("error" in order
            ? order.error instanceof ApiError && order.error.status === 404
              ? " · Associated order was not found."
              : " · Order details are temporarily unavailable."
            : ` · ${statusLabel(order.status)} · Total ${order.total}`)}</p>
          : <p>No associated order.</p>}
      </section>
      {!("error" in state) && <section className={commerceCard}>
          <h2 className="text-xl font-semibold">AI processing and human review</h2>
          <p>AI processing observation: {statusLabel(state.processing.state)}</p>
          {state.processing.latest_generation !== null && <p>Generation {state.processing.latest_generation}
            {state.processing.latest_job_status && ` · ${statusLabel(state.processing.latest_job_status)}`}
            {state.processing.latest_job_outcome && ` · Outcome: ${statusLabel(state.processing.latest_job_outcome)}`}</p>}
          <p>{state.review.pending ? `${state.review.pending_count} pending review record(s)` : "No pending review records"}</p>
          {state.review.latest_decision && <p>Latest human decision: {statusLabel(state.review.latest_decision.outcome)}
            {" · "}<Timestamp value={state.review.latest_decision.decided_at} /></p>}
          {state.reply.awaiting_customer && <p className="break-all">Waiting for customer clarification
            {state.reply.clarification_id ? ` · ${state.reply.clarification_id}` : " · No bound clarification available"}</p>}
      </section>}
      <TicketActions key={`${access.me.id}:${id}`} accountId={access.me.id} ticketId={id} state={"error" in state ? null : state} />
      <section className={commerceCard}>
        <h2 className="text-xl font-semibold">Ticket messages</h2>
        {"error" in messages ? <AdminReadFailure resource="ticket messages" href={href} /> : <>
          {messages.items.length === 0 && <p>No messages on this page.</p>}
          <ol className="divide-y divide-slate-200">
            {messages.items.map((message) => (
              <li className={`space-y-1 p-3 ${message.is_internal ? "bg-amber-50" : ""}`} key={message.id}>
                <p className="font-medium">{message.is_internal ? "Private internal note · " : ""}{senderLabels[message.sender_type]}
                  {" · "}<Timestamp value={message.created_at} /></p>
                {!("error" in state) && state.reply.clarification_id === message.id && <p>Current clarification request</p>}
                <p className="whitespace-pre-wrap wrap-anywhere">{message.content}</p>
                {message.citations?.map((citation) => <p className="break-words" key={citation.chunk_id}>Source: {citation.document_title}</p>)}
              </li>
            ))}
          </ol>
          <Pagination page={messages} path={path} param="messages" />
          {offset < lastOffset && <Link prefetch={false} href={pageHref(path, lastOffset, "messages")} className="underline">Latest page</Link>}
        </>}
      </section>
    </main>
  );
}
