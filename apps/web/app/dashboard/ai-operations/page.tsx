import Link from "next/link";

import { StatusBadge, Timestamp, commerceCard, commerceMain } from "@/app/components/commerce";
import { requireAdmin } from "@/lib/admin-session";
import { getAdminOperations, type AiOperations } from "@/lib/admin-workspaces";
import { AdminAccessNotice, AdminReadFailure, adminReadDenied } from "../notice";
import { WorkspaceRefresh } from "../refresh";

const path = "/dashboard/ai-operations";

function Counts({ entries }: { entries: readonly (readonly [string, number | string])[] }) {
  return <dl className="text-sm">{entries.map(([label, value]) => (
    <div key={label} className="flex justify-between gap-4 border-t border-[var(--line)] py-2">
      <dt className="sp-muted">{label}</dt>
      <dd className="min-w-0 text-right font-medium wrap-anywhere tabular-nums">{value}</dd>
    </div>
  ))}</dl>;
}

function Budget({ entry }: { entry: AiOperations["budgets"][number] }) {
  const policy = entry.policy;
  return (
    <section className={commerceCard}>
      <h3 className="font-semibold">
        {entry.scope === "generation" ? "Generation budget" : "Embedding budget"}
      </h3>
      {entry.state === "not_configured" || !policy
        ? <p>No budget policy is configured. This is different from a malformed policy.</p>
        : <>
          <Counts entries={[
            ["Model", policy.model], ["Requests per minute", policy.rpm],
            ["Tokens per minute", policy.tpm],
            ["Requests per Pacific day", policy.rpd ?? "unlimited"],
            ["Active permits allowed", policy.max_active],
            ["Requests this minute", policy.requests_minute],
            ["Charged input tokens this minute", policy.charged_input_tokens_minute],
            ["Requests this Pacific day", policy.requests_day],
            ["Active permits now", policy.active_permits],
          ]} />
          <p>Minute resets at <Timestamp value={policy.minute_resets_at} />; Pacific day
            {" "}{policy.pacific_day} resets at <Timestamp value={policy.day_resets_at} />.</p>
          <p>Cooldown: {policy.cooldown_state === "none" ? "none"
            : policy.cooldown_state === "active"
              ? <>active until <Timestamp value={policy.cooldown_until ?? policy.minute_resets_at} /></>
              : "expired"}.</p>
        </>}
    </section>
  );
}

function Operations({ data }: { data: AiOperations }) {
  const { queue, metrics } = data;
  return (
    <div className="space-y-6">
      <p className="sp-muted text-sm">Database snapshot: <Timestamp value={data.as_of} /></p>
      <section className={commerceCard}>
        <h2 className="font-semibold">Queue</h2>
        <Counts entries={[
          ["Active jobs", queue.active], ["Due queued jobs", queue.due_queued],
          ["Delayed queued jobs", queue.delayed_queued],
          ["Running with live claims", queue.running_live],
          ["Running with expired claims", queue.running_expired],
          ["Paused AI tickets", queue.paused],
          ["Global queue limit", queue.global_limit ?? "not configured"],
          ["Available slots", queue.available_slots ?? "not configured"],
        ]} />
        <p className="sp-muted text-sm">A live claim is not proof that the worker process is healthy. Schedule state is not a claimability guarantee.</p>
      </section>
      <section className={commerceCard}>
        <h2 className="font-semibold">Up to 10 oldest diagnostics</h2>
        {queue.diagnostics.length === 0 ? <p>No expired running claims or delayed queued jobs.</p> : (
          <div className="overflow-x-auto" role="region" aria-label="Queue diagnostics" tabIndex={0}>
            <table className="sp-table min-w-[50rem]">
              <thead><tr>{["Ticket", "State", "Generation", "Attempts", "Failure code", "Available since", "Lease", "Updated"].map((label) =>
                <th key={label} scope="col">{label}</th>)}</tr></thead>
              <tbody>{queue.diagnostics.map((entry) => (
                <tr key={entry.ticket_id}>
                  <td><Link href={`/dashboard/tickets/${entry.ticket_id}`} prefetch={false}
                    className="font-medium text-[var(--accent)] hover:underline">{entry.ticket_id}</Link></td>
                  <td><StatusBadge value={entry.status} /></td>
                  <td>{entry.generation}</td>
                  <td>{entry.attempt_count}</td>
                  <td>{entry.failure_code ?? "none"}</td>
                  <td><Timestamp value={entry.available_at} /></td>
                  <td>{entry.lease_expires_at ? <>Expires <Timestamp value={entry.lease_expires_at} /></> : "Not held"}</td>
                  <td><Timestamp value={entry.updated_at} /></td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        )}
      </section>
      <section className="space-y-4">
        <h2 className="text-xl font-semibold">Provider budgets</h2>
        <div className="grid gap-4 lg:grid-cols-2">
          {data.budgets.map((entry) => <Budget key={entry.scope} entry={entry} />)}
        </div>
      </section>
      <section className={commerceCard}>
        <h2 className="font-semibold">Worker</h2>
        <p>Worker health: unknown. This service cannot observe the worker&apos;s health file or heartbeat.</p>
      </section>
      <section className={commerceCard}>
        <h2 className="font-semibold">Serving-process metrics</h2>
        {metrics === null ? <p role="status">Serving-process metrics are unavailable for this view.</p> : <>
          <p className="text-sm">Process snapshot: <Timestamp value={metrics.as_of} /> (separate from the
            database snapshot and process-local to this API instance).</p>
          <Counts entries={[
            ["Provider logical calls", metrics.provider_logical_calls],
            ["Retry failures: timeout", metrics.retry_failures.timeout],
            ["Retry failures: rate limited", metrics.retry_failures.rate_limited],
            ["Retry failures: transient", metrics.retry_failures.transient],
            ["Retry failures: fatal", metrics.retry_failures.fatal],
            ["Guardrail: provider budget", metrics.guardrail_observations.provider_budget],
            ["Guardrail: provider cooldown", metrics.guardrail_observations.provider_cooldown],
            ["Guardrail: budget unavailable", metrics.guardrail_observations.provider_budget_unavailable],
            ["Ingestion: succeeded", metrics.ingestion_outcomes.succeeded],
            ["Ingestion: failed", metrics.ingestion_outcomes.failed],
            ["Ingestion: caller cancelled", metrics.ingestion_outcomes.caller_cancelled],
          ]} />
          <h3 className="font-semibold">Ingestion durations (seconds)</h3>
          <Counts entries={(["succeeded", "failed", "caller_cancelled"] as const).map((outcome) => [
            `${outcome}: count / sum / max`,
            `${metrics.ingestion_durations[outcome].count} / ${metrics.ingestion_durations[outcome].sum_seconds} / ${metrics.ingestion_durations[outcome].max_seconds}`,
          ] as const)} />
        </>}
      </section>
    </div>
  );
}

export default async function AiOperationsPage() {
  const access = await requireAdmin(path);
  if (access.kind !== "admin") return <AdminAccessNotice kind={access.kind} />;

  const result = await getAdminOperations(access.token).catch((error: unknown) => ({ error }));
  if ("error" in result && adminReadDenied(result.error, path)) {
    return <AdminAccessNotice kind="denied" />;
  }

  return (
    <main className={commerceMain}>
      <header>
        <h1>AI operations</h1>
        <p className="sp-muted">Observe the queue, provider budgets and serving-process metrics.</p>
      </header>
      <WorkspaceRefresh resource="AI operations" hasSnapshot={!("error" in result)}>
        {"error" in result
          ? <AdminReadFailure resource="AI operations" href={path} />
          : <Operations data={result} />}
      </WorkspaceRefresh>
    </main>
  );
}
