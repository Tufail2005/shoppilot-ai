import Link from "next/link";
import { notFound } from "next/navigation";

import { Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { getEscalation, escalationStatusLabel } from "@/lib/admin-escalations";
import { requireAdmin } from "@/lib/admin-session";
import { statusLabel, uuidParam } from "@/lib/commerce";
import { formatMoney } from "@/lib/currency";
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
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="wrap-anywhere">{"error" in detail ? "Escalation review" : statusLabel(detail.type)}</h1>
          {"error" in detail || <p className="sp-muted break-all text-sm">{detail.id}</p>}
        </div>
        <Link href="/dashboard/escalations" prefetch={false} className="sp-button">Back to escalations</Link>
      </header>
      {"error" in detail ? <AdminReadFailure href={href} resource="this escalation" /> : (
        <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.6fr)]">
          <section className={commerceCard}>
            <h2 className="text-xl font-semibold">Summary</h2>
            <p><span className="sp-badge" data-status={detail.status}>{`Escalation status: ${escalationStatusLabel(detail.status)}`}</span></p>
            <p>Review state: {statusLabel(detail.review.state)}</p>
            <p>Created <Timestamp value={detail.created_at} /></p>
            {detail.resolved_at && <p>
              {detail.status === "superseded" ? "Superseded" : detail.status === "resolved" ? "Legacy resolution" : "Decision recorded"}
              {" · "}<Timestamp value={detail.resolved_at} />
            </p>}
            {detail.resolved_by && <p className="break-all">Administrator: {detail.resolved_by}</p>}
            {detail.ticket && <>
              <p className="break-words">{detail.ticket.subject} · {statusLabel(detail.ticket.status)}</p>
              <p className="break-all">Assignment: {detail.ticket.assigned_to_type === "ai" ? "AI" :
                detail.ticket.assigned_admin_id === access.me.id ? "You" : "Another administrator"}</p>
              <Link href={`/dashboard/tickets/${detail.ticket.id}`} prefetch={false} className="sp-button">Open ticket workspace</Link>
            </>}
            {detail.order && <p className="wrap-anywhere">Order <Link className="text-[var(--accent)] underline"
              href={`/dashboard/orders/${detail.order.id}`} prefetch={false}>{detail.order.id}</Link> · {statusLabel(detail.order.status)} · Total {formatMoney(detail.order.total, detail.refund?.currency ?? "USD")}</p>}
          </section>
          <section className={commerceCard}>
            <h2 className="text-xl font-semibold">Reviewed information</h2>
            {detail.message ? <div className="rounded-lg border border-[var(--line)] bg-[var(--canvas)] p-3">
              <h3 className="font-semibold">Linked AI reply</h3>
              <p className="sp-muted text-xs"><Timestamp value={detail.message.created_at} /></p>
              <p className="mt-2 whitespace-pre-wrap wrap-anywhere">{detail.message.content}</p>
              {detail.message.citations?.map((citation) => <p className="sp-muted wrap-anywhere text-sm" key={citation.chunk_id}>Source: {citation.document_title}</p>)}
            </div> : <p className="sp-muted text-sm">No linked AI reply is available.</p>}
            <details open className="border-t border-[var(--line)] pt-2">
              <summary className="cursor-pointer font-semibold">Proposal evidence</summary>
              {detail.proposal.required_decision && <p>Proposed action: {statusLabel(detail.proposal.required_decision)}</p>}
              {detail.proposal.reason && <p className="wrap-anywhere">Proposal reason: {statusLabel(detail.proposal.reason)}</p>}
              <p className="wrap-anywhere text-sm">Review fingerprint: <code>{detail.proposal.fingerprint}</code></p>
            </details>
            {detail.job && <details className="border-t border-[var(--line)] pt-2">
              <summary className="cursor-pointer font-semibold">AI job evidence</summary>
              <p className="wrap-anywhere">Job {detail.job.id} · Generation {detail.job.generation} · {statusLabel(detail.job.status)}
                {detail.job.outcome && ` · ${statusLabel(detail.job.outcome)}`}</p>
            </details>}
            {detail.refund && <details open className="border-t border-[var(--line)] pt-2">
              <summary className="cursor-pointer font-semibold">Refund review</summary>
              {detail.refund.calculated_amount !== null && (
                <p>Proposed amount: {formatMoney(detail.refund.calculated_amount, detail.refund.currency)} ({detail.refund.currency})</p>
              )}
              <p>Approval disposition: {statusLabel(detail.refund.disposition)}</p>
              <p>Reserved amount: {formatMoney(detail.refund.reserved_amount, detail.refund.currency)}</p>
              <p>
                Settlement: {statusLabel(detail.refund.settlement)}
                {detail.scope === "commerce"
                  ? " (simulated commerce settlement)."
                  : ". Ticket-based escalations do not settle payments here."}
              </p>
              {detail.refund.settled_at && (
                <p className="sp-muted text-sm">
                  Settled (simulated): <Timestamp value={detail.refund.settled_at} />
                </p>
              )}
              {detail.refund.settlement_ref && (
                <p className="sp-muted break-all text-sm">
                  Settlement ref: <code>{detail.refund.settlement_ref}</code>
                </p>
              )}
            </details>}
          </section>
        </div>
      )}
      <EscalationDecision key={`${access.me.id}:${id}`} accountId={access.me.id} detail={"error" in detail ? null : detail} />
    </main>
  );
}
