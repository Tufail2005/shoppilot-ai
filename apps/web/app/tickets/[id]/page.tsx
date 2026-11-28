import Link from "next/link";
import { notFound } from "next/navigation";

import { CommerceFailure, Pagination, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { CustomerAccessNotice, CustomerPage } from "@/app/components/customer-page";
import { getTicket, listTicketMessages, pageHref, parseOffset, uuidParam } from "@/lib/commerce";
import { requireCustomer } from "@/lib/customer-session";
import { TicketSummary } from "../ticket-summary";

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
  const messages = "error" in ticket ? null : await listTicketMessages(access.token, id, offset)
    .catch((error: unknown) => ({ error }));
  return (
    <CustomerPage me={access.me}>
      <main className={commerceMain}>
        <Link href="/tickets" prefetch={false} className="underline">Back to tickets</Link>
        {"error" in ticket ? <CommerceFailure error={ticket.error} href={href} resource="this ticket" detail /> : (
          <>
            <header className={commerceCard}>
              <h1 className="break-words text-3xl font-semibold">{ticket.subject}</h1>
              <p className="break-all text-sm">Ticket {ticket.id}</p>
              <p className="whitespace-pre-wrap break-words">{ticket.description ?? "No description provided."}</p>
              <TicketSummary ticket={ticket} />
            </header>
            <section className={commerceCard}>
              <h2 className="text-xl font-semibold">Messages</h2>
              {messages && ("error" in messages
                ? <CommerceFailure error={messages.error} href={href} resource="ticket messages" detail />
                : messages.total === 0 ? <p>No messages yet.</p> : (
                  <>
                    <ol className="divide-y divide-slate-200">
                      {messages.items.map((message) => (
                        <li key={message.id} className="space-y-1 py-3">
                          <p className="text-sm text-slate-600">
                            {senders[message.sender_type]} · <Timestamp value={message.created_at} />
                          </p>
                          <p className="whitespace-pre-wrap break-words">{message.content}</p>
                        </li>
                      ))}
                    </ol>
                    <Pagination page={messages} path={path} param="messages" />
                  </>
                ))}
            </section>
          </>
        )}
      </main>
    </CustomerPage>
  );
}
