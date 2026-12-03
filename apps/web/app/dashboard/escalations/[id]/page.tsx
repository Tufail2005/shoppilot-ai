import Link from "next/link";
import { notFound } from "next/navigation";

import { Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { getEscalation, escalationStatusLabel } from "@/lib/admin-escalations";
import { requireAdmin } from "@/lib/admin-session";
import { statusLabel, uuidParam } from "@/lib/commerce";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../../notice";
import { EscalationDecision } from "./decision";

export default async function ReviewPage({ params }: PageProps<"/dashboard/escalations/[id]">) {
  const id = uuidParam((await params).id);
  const href = id ? `/dashboard/escalations/${id}` : "/dashboard/escalations";
  const access = await requireAdmin(href);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;
  if (!id) notFound();
  const detail = await getEscalation(access.token, id).catch((error: unknown) => ({ error }));
  if ("error" in detail && adminReadDenied(detail.error, href, true)) return <AdminAccessNotice kind="denied" />;
  return (
    <main className={commerceMain}>
      <Link href="/dashboard/escalations" prefetch={false} className="underline">Back to escalations</Link>
      {"error" in detail ? <AdminReadFailure href={href} resource="this escalation" /> : (
        <>
          <header className={commerceCard}>
            <h1 className="break-words text-3xl font-semibold">{statusLabel(detail.type)}</h1>
            <p>Escalation status: {escalationStatusLabel(detail.status)}</p>
            <p>Review state: {statusLabel(detail.review.state)}</p>
            <p className="break-all">{detail.id} · <Timestamp value={detail.created_at} /></p>
            {detail.resolved_at && <p>
              {detail.status === "superseded" ? "Superseded" : detail.status === "resolved" ? "Legacy resolution" : "Decision recorded"}
              {" · "}<Timestamp value={detail.resolved_at} />
            </p>}
            {detail.resolved_by && <p className="break-all">Administrator: {detail.resolved_by}</p>}
          </header>
          <section className={commerceCard}>
            <h2 className="text-xl font-semibold">Reviewed information</h2>
            {detail.ticket && <>
              <p className="break-words">{detail.ticket.subject} · {statusLabel(detail.ticket.status)}</p>
              <p className="break-all">Assignment: {detail.ticket.assigned_to_type === "ai" ? "AI" :
                detail.ticket.assigned_admin_id === access.me.id ? "You" : "Another administrator"}</p>
              <Link href={`/dashboard/tickets/${detail.ticket.id}`} prefetch={false} className="underline">Open ticket workspace</Link>
            </>}
            {detail.order && <p className="break-all">Order {detail.order.id} · {statusLabel(detail.order.status)} · Total {detail.order.total}</p>}
            {detail.job && <p className="break-all">Job {detail.job.id} · Generation {detail.job.generation} · {statusLabel(detail.job.status)}
              {detail.job.outcome && ` · ${statusLabel(detail.job.outcome)}`}</p>}
            {detail.proposal.required_decision && <p>Proposed action: {statusLabel(detail.proposal.required_decision)}</p>}
            {detail.proposal.reason && <p className="break-words">Proposal reason: {statusLabel(detail.proposal.reason)}</p>}
            <p className="break-all">Review fingerprint: <code>{detail.proposal.fingerprint}</code></p>
          </section>
          {detail.refund && <section className={commerceCard}>
            <h2 className="text-xl font-semibold">Refund review</h2>
            {detail.refund.calculated_amount !== null && <p>Proposed amount: {detail.refund.currency} {detail.refund.calculated_amount}</p>}
            <p>Internal disposition: {statusLabel(detail.refund.disposition)}</p>
            <p>Internal reservation: {detail.refund.currency} {detail.refund.reserved_amount}</p>
            <p>Settlement: {statusLabel(detail.refund.settlement)}. This workspace does not settle payments.</p>
          </section>}
          {detail.message && <section className={commerceCard}>
            <h2 className="text-xl font-semibold">Linked AI reply</h2>
            <Timestamp value={detail.message.created_at} />
            <p className="whitespace-pre-wrap break-words">{detail.message.content}</p>
            {detail.message.citations?.map((citation) => <p className="break-words" key={citation.chunk_id}>Source: {citation.document_title}</p>)}
          </section>}
        </>
      )}
      <EscalationDecision key={`${access.me.id}:${id}`} accountId={access.me.id} detail={"error" in detail ? null : detail} />
    </main>
  );
}
