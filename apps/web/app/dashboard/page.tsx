import Link from "next/link";
import { Activity, FileText, Inbox, ShieldAlert } from "lucide-react";

import { Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { getAdminOverview, type AdminOverview } from "@/lib/admin-overview";
import { requireAdmin } from "@/lib/admin-session";
import { AdminAccessNotice, adminReadDenied } from "./notice";
import { WorkspaceRefresh } from "./refresh";

type CountEntry = readonly [label: string, count: number];

function Counts({ title, entries, empty }: {
  title: string;
  entries: readonly CountEntry[];
  empty: string;
}) {
  const total = entries.reduce((sum, [, count]) => sum + count, 0);
  return (
    <section className={commerceCard}>
      <h2 className="font-semibold">{title}</h2>
      {total === 0 ? <p className="sp-muted text-sm">{empty}</p> : (
        <dl className="space-y-2 text-sm">
          {entries.map(([label, count]) => (
            <div key={label} className="grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 gap-y-1">
              <dt className="sp-muted">{label}</dt>
              <dd className="font-semibold tabular-nums">{count}</dd>
              <dd className="col-span-2 h-1.5 overflow-hidden rounded-full bg-[var(--canvas)]" aria-hidden="true">
                <div className="h-full rounded-full bg-[var(--accent)]" style={{ width: `${count / total * 100}%` }} />
              </dd>
            </div>
          ))}
        </dl>
      )}
    </section>
  );
}

function Snapshot({ data }: { data: AdminOverview }) {
  const { tickets, escalations, jobs, documents } = data;
  const status = tickets.by_status;
  const cards = [
    { label: "Open tickets", count: status.open, Icon: Inbox, tone: "bg-indigo-50 text-indigo-700" },
    { label: "Pending ticket escalations", count: escalations.pending, Icon: ShieldAlert, tone: "bg-amber-50 text-amber-800" },
    { label: "AI jobs with live claims", count: jobs.running_live, Icon: Activity, tone: "bg-violet-50 text-violet-700" },
    { label: "Ready knowledge-base documents", count: documents.ready, Icon: FileText, tone: "bg-emerald-50 text-emerald-700" },
  ];
  return (
    <>
      <p className="sp-muted text-sm">Database snapshot: <Timestamp value={data.as_of} /></p>
      <dl aria-label="Operational summary" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {cards.map(({ label, count, Icon, tone }) => (
          <div key={label} className={commerceCard}>
            <dt className="sp-muted flex flex-col items-start gap-2 text-sm">
              <span className={`rounded-lg p-2 ${tone}`}><Icon aria-hidden="true" size={17} /></span>
              {label}
            </dt>
            <dd className="text-3xl font-semibold tabular-nums">{count}</dd>
          </div>
        ))}
      </dl>
      <div className="grid gap-4 sm:grid-cols-2">
        <Counts title="Ticket status" empty="No tickets." entries={[
          ["Open", status.open], ["In progress", status.in_progress],
          ["Waiting for customer", status.waiting_customer], ["Escalated", status.escalated],
          ["Resolved", status.resolved], ["Closed", status.closed],
        ]} />
        <Counts title="Assignment on unresolved tickets" empty="No unresolved tickets." entries={[
          ["AI assigned", tickets.by_assignment.ai], ["Administrator assigned", tickets.by_assignment.admin],
        ]} />
        <Counts title="AI queue and paused tickets" empty="No queued jobs, running claims, or paused AI tickets." entries={[
          ["Due queued jobs", jobs.due_queued], ["Delayed queued jobs", jobs.delayed_queued],
          ["Jobs with live claims", jobs.running_live], ["Jobs with expired claims", jobs.running_expired],
          ["Paused AI tickets", jobs.paused],
        ]} />
        <Counts title="Knowledge-base status" empty="No documents." entries={[
          ["Ready", documents.ready], ["Processing", documents.processing], ["Failed", documents.failed],
        ]} />
      </div>
      <section className={commerceCard}>
        <h2 className="font-semibold">Recent pending ticket escalations</h2>
        {escalations.recent_pending.length === 0 ? <p>No pending ticket escalations.</p> : (
          <>
            <p className="sp-muted text-sm">Pending records may require further checks before a decision.</p>
            <ul className="space-y-2">
              {escalations.recent_pending.map(({ id, created_at }) => (
                <li key={id} className="flex flex-wrap justify-between gap-x-3 border-t border-[var(--line)] pt-2 text-sm">
                  <Link href={`/dashboard/escalations/${id}`} prefetch={false}
                    className="break-all font-semibold text-[var(--accent)] hover:underline">Review {id}</Link>
                  <Timestamp value={created_at} />
                </li>
              ))}
            </ul>
          </>
        )}
      </section>
    </>
  );
}

export default async function Dashboard() {
  const path = "/dashboard";
  const access = await requireAdmin(path);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;

  const result = await getAdminOverview(access.token).catch((error: unknown) => ({ error }));
  if ("error" in result && adminReadDenied(result.error, path)) {
    return <AdminAccessNotice kind="denied" />;
  }

  return (
    <main className={commerceMain}>
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1>Operational overview</h1>
          <p className="sp-muted">A current snapshot of tickets, escalations, AI jobs and documents.</p>
        </div>
        <Link href="/dashboard/escalations" prefetch={false} className="sp-button sp-primary">Review escalations</Link>
      </header>
      <WorkspaceRefresh resource="the overview" hasSnapshot={!("error" in result)}>
        {"error" in result ? (
          <p className={commerceCard} role="alert">Could not load the operational overview.</p>
        ) : <Snapshot data={result} />}
      </WorkspaceRefresh>
    </main>
  );
}
