import Link from "next/link";
import { notFound } from "next/navigation";

import { CommerceFailure, Pagination, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { getTicket, getTicketProcessing, listTicketMessages, pageHref, parseOffset, uuidParam } from "@/lib/commerce";
import { requireCustomer } from "@/lib/customer-session";
import { TicketSummary } from "../ticket-summary";
import { TicketProcessingPanel } from "./ticket-processing";

const senders = { customer: "Customer", ai: "AI", admin: "Administrator" };

export default async function TicketPage({ params, searchParams }: PageProps<"/tickets/[id]">) {
  const id = uuidParam((await params).id);
  const offset = parseOffset((await searchParams).messages);
  const path = id ? `/tickets/${id}` : "/tickets";
  const href = pageHref(path, offset, "messages");
  const access = await requireCustomer(href);
  if (access.kind !== "customer") return <CustomerAccessNotice kind={access.kind} />;
  if (!id) notFound();

  const ticket = await getTicket(access.token, id).catch((error: unknown) => ({ error }));
  const [messages, processing] = "error" in ticket ? [null, null] : await Promise.all([
    listTicketMessages(access.token, id, offset).catch((error: unknown) => ({ error })),
    getTicketProcessing(access.token, id).catch(() => null),
  ]);
  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <Link href="/tickets" prefetch={false} className="text-sm font-medium text-[var(--accent)] hover:underline">Back to tickets</Link>
        {"error" in ticket ? <CommerceFailure error={ticket.error} href={href} resource="this ticket" detail /> : (
          <>
            <header className="space-y-1">
              <h1 className="[overflow-wrap:anywhere]">{ticket.subject}</h1>
              <p className="sp-muted break-all text-sm">Ticket {ticket.id}</p>
            </header>
            <section aria-label="Ticket details" className={commerceCard}>
              <TicketSummary ticket={ticket} />
              <div className="mt-3 space-y-1 border-t border-[var(--line)] pt-3 text-sm">
                <h2 className="font-semibold">Description</h2>
                <p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{ticket.description ?? "No description provided."}</p>
              </div>
            </section>
            <section className={commerceCard}>
              <h2 className="text-xl font-semibold">Messages</h2>
              {messages && ("error" in messages
                ? <CommerceFailure error={messages.error} href={href} resource="ticket messages" detail />
                : messages.total === 0 ? <p>No messages yet.</p> : (
                  <>
                    <ol className="space-y-3 py-2">
                      {messages.items.map((message) => {
                        const own = message.sender_type === "customer";
                        return (
                          <li key={message.id} className={`flex items-start gap-2.5 ${own ? "flex-row-reverse" : ""}`}>
                            <span aria-hidden="true" className={`grid size-8 shrink-0 place-items-center rounded-full text-xs font-semibold ${
                              own ? "bg-[var(--accent)] text-white" : "border border-[var(--line)] bg-[var(--canvas)] text-[var(--accent)]"
                            }`}>
                              {message.sender_type === "ai" ? "AI" : own ? "You" : "S"}
                            </span>
                            <div className={`min-w-0 max-w-[min(38rem,90%)] rounded-lg border border-[var(--line)] px-3 py-2 ${
                              own ? "bg-[var(--canvas)]" : "bg-[var(--surface)]"
                            }`}>
                              <p className="sp-muted flex flex-wrap items-baseline gap-x-2 text-xs">
                                <strong className="text-[var(--ink)]">{senders[message.sender_type]}</strong>
                                <Timestamp value={message.created_at} />
                              </p>
                              <p className="mt-1 whitespace-pre-wrap text-sm [overflow-wrap:anywhere]">{message.content}</p>
                              {message.citations?.map((citation) => <p key={citation.chunk_id} className="sp-muted mt-1 text-xs [overflow-wrap:anywhere]">
                                Source: {citation.document_title}
                              </p>)}
                            </div>
                          </li>
                        );
                      })}
                    </ol>
                    <Pagination page={messages} path={path} param="messages" />
                  </>
                ))}
              <div className="mt-2 border-t border-[var(--line)] pt-3">
                <TicketProcessingPanel key={`${access.me.id}:${ticket.id}`} accountId={access.me.id}
                  ticketId={ticket.id} initial={processing} />
              </div>
            </section>
          </>
        )}
      </main>
    </CustomerPage>
  );
}
