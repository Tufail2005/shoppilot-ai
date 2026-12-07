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
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="wrap-anywhere">{ticket.subject}</h1>
          <p className="sp-muted break-all text-sm">Ticket {ticket.id}</p>
        </div>
        <Link href="/dashboard/tickets" prefetch={false} className="sp-button">Back to tickets</Link>
      </header>
      <div className="grid items-start gap-4 xl:grid-cols-[minmax(18rem,1fr)_minmax(0,2fr)]">
      <div className="min-w-0 space-y-4">
      <section className={commerceCard}>
        <h2 className="font-semibold">Ticket details</h2>
        <div>
          <p className="sp-muted text-sm">Customer</p>
          {ticket.customer_label?.display_name && <p className="wrap-anywhere font-medium">{ticket.customer_label.display_name}</p>}
          <p className="sp-muted wrap-anywhere text-xs">{ticket.customer_id}</p>
        </div>
        <TicketFacts accountId={access.me.id} ticket={"error" in state ? ticket : {
          ...ticket, status: state.status, priority: state.priority,
          assigned_to_type: state.assignment.type, assigned_admin_id: state.assignment.admin_id,
        }} />
      </section>
      <section className={commerceCard}>
        <h2 className="text-xl font-semibold">Customer request</h2>
        <p className="whitespace-pre-wrap wrap-anywhere">{ticket.description ?? "No description provided."}</p>
        {ticket.order_id ? <p className="wrap-anywhere">Related order {order && !("error" in order)
          ? <Link href={`/dashboard/orders/${order.id}`} prefetch={false} className="text-[var(--accent)] underline">{order.id}</Link>
          : <span>{ticket.order_id}</span>}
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
      </div>
      <div className="min-w-0 space-y-4">
      <section className={commerceCard}>
        <h2 className="text-xl font-semibold">Ticket messages</h2>
        <p className="sp-muted text-sm">Conversation and administrator-only notes.</p>
        {"error" in messages ? <AdminReadFailure resource="ticket messages" href={href} /> : <>
          {messages.items.length === 0 && <p>No messages on this page.</p>}
          <ol className="space-y-3">
            {messages.items.map((message) => (
              <li className={`space-y-1 rounded-lg border border-[var(--line)] p-3 ${message.is_internal ? "bg-amber-50" : "bg-[var(--canvas)]"}`} key={message.id}>
                <p className="font-medium">{message.is_internal ? "Private internal note · " : ""}{senderLabels[message.sender_type]}
                  {" · "}<span className="sp-muted text-xs"><Timestamp value={message.created_at} /></span></p>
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
      <TicketActions key={`${access.me.id}:${id}`} accountId={access.me.id} ticketId={id} state={"error" in state ? null : state} />
      </div>
      </div>
    </main>
  );
}
