import Link from "next/link";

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
  return (
    <section className={commerceCard}>
      <h2 className="font-semibold">{title}</h2>
      {entries.every(([, count]) => count === 0) ? <p>{empty}</p> : (
        <dl>
          {entries.map(([label, count]) => (
            <div key={label} className="flex justify-between gap-4 border-t border-black/10 py-1">
              <dt>{label}</dt>
              <dd>{count}</dd>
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
  const cards: CountEntry[] = [
    ["Open tickets", status.open],
    ["Pending ticket escalations", escalations.pending],
    ["AI jobs with live claims", jobs.running_live],
    ["Ready knowledge-base documents", documents.ready],
  ];
  return (
    <>
      <p className="text-sm">Database snapshot: <Timestamp value={data.as_of} /></p>
      <dl aria-label="Operational summary" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        {cards.map(([label, count]) => (
          <div key={label} className={commerceCard}>
            <dt>{label}</dt>
            <dd className="text-2xl font-semibold tabular-nums">{count}</dd>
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
            <p>Pending records may require further checks before a decision.</p>
            <ul className="space-y-2">
              {escalations.recent_pending.map(({ id, created_at }) => (
                <li key={id} className="flex flex-wrap gap-x-3">
                  <Link href={`/dashboard/escalations/${id}`} prefetch={false}
                    className="break-all underline">Review {id}</Link>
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
      <h1 className="text-3xl font-semibold">Operational overview</h1>
      <WorkspaceRefresh resource="the overview" hasSnapshot={!("error" in result)}>
        {"error" in result ? (
          <p className={commerceCard} role="alert">Could not load the operational overview.</p>
        ) : <Snapshot data={result} />}
      </WorkspaceRefresh>
    </main>
  );
}
