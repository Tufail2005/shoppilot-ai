import Link from "next/link";
import type { ReactNode } from "react";
import type { AdminAnalytics, Daily } from "@/lib/admin-analytics";

const number = new Intl.NumberFormat("en", { maximumFractionDigits: 3 });
const percent = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
const show = (value: number | null, unit = "") => value === null ? "—" : `${number.format(value)}${unit}`;
const share = (value: number | null, numerator: number, denominator: number) =>
  value === null ? `${show(numerator)} / ${show(denominator)} · insufficient data`
    : `${percent.format(value)} (${show(numerator)} / ${show(denominator)})`;
const label = (value: string) => value.replaceAll("_", " ");
const card = "space-y-3 rounded border border-black/15 bg-white p-4 sm:p-5";

function Values({ items }: { items: [string, ReactNode][] }) {
  return <dl className="grid gap-3 text-sm sm:grid-cols-2 lg:grid-cols-3">
    {items.map(([name, value]) => <div key={name}><dt>{name}</dt><dd className="font-semibold">{value}</dd></div>)}
  </dl>;
}

function Table({ caption, columns, rows }: {
  caption: string; columns: string[]; rows: { key: string; cells: ReactNode[] }[];
}) {
  return <div className="overflow-x-auto" tabIndex={0} role="region" aria-label={caption}>
    <table className="min-w-full border-collapse text-left text-sm">
      <caption className="pb-2 text-left font-semibold">{caption}</caption>
      <thead><tr>{columns.map((column) =>
        <th className="border-b px-2 py-1 align-bottom" scope="col" key={column}>{column}</th>)}</tr></thead>
      <tbody>{rows.map(({ key, cells }) => <tr key={key}>
        <th className="whitespace-nowrap border-b px-2 py-1 font-medium" scope="row">{cells[0]}</th>
        {cells.slice(1).map((cell, index) =>
          <td className="border-b px-2 py-1 align-top" key={columns[index + 1]}>{cell}</td>)}
      </tr>)}</tbody>
    </table>
  </div>;
}

function CountBars({ days, title, value }: { days: Daily[]; title: string; value: (row: Daily) => number }) {
  const max = Math.max(1, ...days.map(value));
  return <figure className="min-w-0">
    <figcaption className="text-sm font-medium">{title} · completed UTC dates · zero baseline</figcaption>
    {days.every((day) => !value(day)) ? <p className="text-sm">No observed events on completed dates.</p>
      : <svg aria-label={`${title}; exact daily counts follow in the table`} role="img"
        viewBox={`0 0 ${Math.max(7, days.length) * 5} 72`} preserveAspectRatio="none"
        className="h-24 w-full text-[#385751]">
        <path d={`M0 70H${Math.max(7, days.length) * 5}`} stroke="currentColor" strokeWidth="1" />
        {days.map((day, index) => {
          const height = value(day) * 66 / max;
          return <rect key={day.date} x={index * 5 + 1} y={70 - height} width="3" height={height} fill="currentColor" />;
        })}
      </svg>}
  </figure>;
}

function DurationPlot({ days }: { days: Daily[] }) {
  const max = Math.max(1, ...days.map((day) => day.resolution_time.p90_seconds ?? 0));
  if (days.every((day) => day.resolution_time.n === 0)) return <p>No qualifying durations on completed dates.</p>;
  return <figure>
    <figcaption className="text-sm">Daily median (circle) and p90 (square) in seconds. Gaps have no qualifying sample.</figcaption>
    <svg aria-label="Resolution elapsed time on completed UTC dates; exact values follow in the table" role="img"
      viewBox={`0 0 ${Math.max(7, days.length) * 5} 75`} preserveAspectRatio="none"
      className="h-28 w-full text-[#385751]">
      <path d={`M0 70H${Math.max(7, days.length) * 5}`} stroke="currentColor" />
      {days.map(({ date, resolution_time: { median_seconds: median, p90_seconds: p90 } }, index) =>
        median !== null && p90 !== null && <g key={date}>
          <rect x={index * 5 + 1} y={67 - p90 * 62 / max} width="3" height="4" stroke="currentColor" fill="white" />
          <circle cx={index * 5 + 2.5} cy={70 - median * 62 / max} r="1.3" fill="currentColor" />
        </g>)}
    </svg>
  </figure>;
}

export function AnalyticsReport({ data, refreshedAt }: {
  data: AdminAnalytics; refreshedAt?: number | null;
}) {
  const { range, tickets, attribution, escalations, human, worker, chat, tools, daily } = data;
  const feedback = chat.feedback;
  const elapsed = tickets.resolution_time;
  const decision = escalations.decision_time;
  return <>
    <p className="text-sm">Reporting timezone: <strong>{range.timezone}</strong>. Effective interval:
      {" "}<time>{range.start_at}</time> through <time>{range.end_at}</time> (exclusive).
      {" "}Last successful refresh: {refreshedAt
        ? <time dateTime={new Date(refreshedAt).toISOString()}>{new Date(refreshedAt).toISOString()}</time>
        : "not recorded"}.
      {" "}Database snapshot: <time>{range.as_of}</time>.</p>
    <section className={card}>
      <h2 className="text-xl font-semibold">Ticket activity</h2>
      <Values items={[
        ["Tickets created", show(tickets.created)], ["Tickets first recorded resolved", show(tickets.first_recorded_resolved)],
        ["Recorded resolution events", show(tickets.resolution_events)], ["Recorded reopen events", show(tickets.reopen_events)],
        ["Recorded close events", show(tickets.close_events)],
      ]} />
      <p className="text-sm">Counts use retained tickets and recorded transitions. Legacy history may be incomplete.
        {" "}<Link prefetch={false} href="/dashboard" className="underline">View current backlog in Overview</Link>.</p>
      <div className="grid gap-4 sm:grid-cols-2">
        <CountBars days={daily} title="Tickets created" value={(day) => day.tickets_created} />
        <CountBars days={daily} title="Tickets first recorded resolved" value={(day) => day.first_recorded_resolved} />
      </div>
      <details open={daily.length <= 7}><summary className="cursor-pointer">Show exact ticket counts by date</summary>
        <Table caption="Daily ticket activity (UTC)" columns={["Date", "Created", "First recorded resolved", "Resolution events", "Reopened", "Closed"]}
          rows={daily.map((day) => ({ key: day.date, cells: [day.date, show(day.tickets_created),
            show(day.first_recorded_resolved), show(day.resolution_events), show(day.reopen_events), show(day.close_events)] }))} />
      </details>
    </section>
    <section className={card}>
      <h2 className="text-xl font-semibold">Resolution attribution</h2>
      <Values items={[
        ["Recorded AI-only resolution share", share(attribution.ai_only_share, attribution.ai_only, attribution.total)],
        ["Human-involved share", share(attribution.human_involved_share, attribution.human_involved, attribution.total)],
        ["Unknown share", share(attribution.unknown_share, attribution.unknown, attribution.total)],
        ["Known attribution coverage", share(attribution.known_share, attribution.ai_only + attribution.human_involved, attribution.total)],
      ]} />
      <p className="text-sm">Lifetime evidence before the first recorded resolution determines attribution. Unknown history remains in the denominator. A pending escalation is not a human action.</p>
    </section>
    <section className={card}>
      <h2 className="text-xl font-semibold">Elapsed resolution time</h2>
      <Values items={[
        ["Median", show(elapsed.median_seconds, " s")], ["p90", show(elapsed.p90_seconds, " s")], ["Qualifying tickets", show(elapsed.n)],
        ["Missing creation excluded", show(elapsed.missing_creation)], ["Invalid elapsed time excluded", show(elapsed.invalid_duration)],
        ["Earlier unrecorded resolution indicated", show(elapsed.earlier_resolution_unobserved)],
      ]} />
      <p className="text-sm">Calendar elapsed time includes customer waiting. Tickets without a recorded resolution cannot be dated. A dash means insufficient samples.</p>
      <DurationPlot days={daily} />
      <details><summary className="cursor-pointer">Show exact resolution times by date</summary>
        <Table caption="Daily resolution time (UTC)" columns={["Date", "Qualifying tickets", "Median (seconds)", "p90 (seconds)"]}
          rows={daily.map((day) => ({ key: day.date, cells: [day.date, show(day.resolution_time.n),
            show(day.resolution_time.median_seconds), show(day.resolution_time.p90_seconds)] }))} />
      </details>
    </section>
    <section className={card}>
      <h2 className="text-xl font-semibold">Escalation and human intervention</h2>
      <Values items={[
        ["Escalation proposals", show(escalations.proposals)], ["Distinct escalated tickets", show(escalations.unique_tickets)],
        ["Approved reviews", show(escalations.approved)], ["Rejected reviews", show(escalations.rejected)],
        ["Acknowledged reviews", show(escalations.acknowledged)], ["System supersessions", show(escalations.superseded)],
        ["Decision latency median", show(decision.median_seconds, " s")], ["Decision latency p90", show(decision.p90_seconds, " s")],
        ["Decision latency samples / excluded", `${show(decision.n)} / ${show(decision.excluded)}`],
        ["Tickets with human actions", show(human.tickets_with_action)], ["Takeovers", show(human.takeovers)],
        ["Public administrator replies", show(human.public_replies)], ["Returns to AI", show(human.returns_to_ai)],
      ]} />
      <p className="text-sm">Ticket-linked proposals and committed review/operation records only. Pending and superseded proposals are not rejections.
        {" "}<Link prefetch={false} href="/dashboard/escalations" className="underline">Open live reviews</Link>.</p>
      <div className="grid gap-4 sm:grid-cols-2">
        <CountBars days={daily} title="Escalation proposals" value={(day) => day.escalation_proposals} />
        <CountBars days={daily} title="Takeovers" value={(day) => day.takeovers} />
      </div>
      <details><summary className="cursor-pointer">Show exact escalation and intervention counts by date</summary>
        <Table caption="Daily escalation and human actions (UTC)" columns={["Date", "Proposals", "Distinct escalated", "Approved",
          "Rejected", "Acknowledged", "Superseded", "Takeovers", "Public replies", "Returns to AI"]}
          rows={daily.map((d) => ({ key: d.date, cells: [d.date, ...[d.escalation_proposals, d.unique_escalated_tickets,
            d.approved, d.rejected, d.acknowledged, d.superseded, d.takeovers, d.public_replies, d.returns_to_ai].map((n) => show(n))] }))} />
      </details>
    </section>
    <section className={card}>
      <h2 className="text-xl font-semibold">Worker history</h2>
      <Values items={Object.entries(worker).map(([key, value]) => [label(key), show(value)])} />
      <p className="text-sm">Retained jobs and recorded events. A claim does not prove processing started; scheduling a retry does not execute it.
        {" "}<Link prefetch={false} href="/dashboard/ai-operations" className="underline">View current queue and provider budgets</Link>.</p>
    </section>
    <section className={card}>
      <h2 className="text-xl font-semibold">Chat usage and feedback</h2>
      <Values items={[
        ["Conversations created", show(chat.conversations_created)], ["Completed linked turns", show(chat.completed_turns)],
        ["Average completed turns per conversation with a turn", `${show(chat.average_completed_turns)} (${show(chat.completed_turns)} / ${show(chat.conversations_with_completed_turns)})`],
        ["Replies with citations", share(chat.citation_share, chat.cited_replies, chat.completed_turns)],
        ["Positive chat feedback", share(feedback.positive_share, feedback.positive, feedback.rated)],
        ["Rating coverage", share(feedback.rated_share, feedback.rated, feedback.eligible)],
        ["Positive / negative ratings", `${show(feedback.positive)} / ${show(feedback.negative)}`],
      ]} />
      <p className="text-sm">Current ratings on assistant messages created in the period. Replacing a rating changes that cohort’s counts. Citation presence does not measure AI accuracy.</p>
      <div className="grid gap-4 sm:grid-cols-2">
        <CountBars days={daily} title="Conversations created" value={(day) => day.conversations_created} />
        <CountBars days={daily} title="Messages currently rated" value={(day) => day.feedback.rated} />
      </div>
      <details><summary className="cursor-pointer">Show chat and feedback by date</summary>
        <Table caption="Daily chat and current feedback (UTC)" columns={["Date", "Conversations created", "Completed turns", "Conversations with turns", "Cited", "Positive", "Negative", "Rated", "Eligible"]}
          rows={daily.map((d) => ({ key: d.date, cells: [d.date, ...[d.conversations_created, d.completed_turns,
            d.conversations_with_completed_turns, d.cited_replies, d.feedback.positive, d.feedback.negative,
            d.feedback.rated, d.feedback.eligible].map((n) => show(n))] }))} />
      </details>
    </section>
    <section className={card}>
      <h2 className="text-xl font-semibold">Recorded tool execution</h2>
      <p className="text-sm">Best-effort recordings only. Empty and incomplete results can be valid executions; denial is not a security violation.
        {" "}Unclassifiable recordings excluded: {show(tools.excluded_unclassifiable)}.</p>
      <p className="text-sm">{tools.worker_window
        ? `Ticket investigation reporting window: ${tools.worker_window.start_at} through ${tools.worker_window.end_at} (UTC, exclusive).`
        : "Ticket investigation recordings are unavailable for this date range."}</p>
      {tools.groups.length === 0 ? <p>No eligible recordings in the available windows.</p> :
        <Table caption="Tool outcome distribution and latency" columns={["Scope / tool", "Recorded", "Outcomes", "Recorded execution-success share",
          "Operational issue share", "Latency n", "Mean (ms)", "Median (ms)", "p95 (ms)"]} rows={tools.groups.map((group) => {
          const success = (group.outcomes.ok ?? 0) + (group.outcomes.empty ?? 0) + (group.outcomes.incomplete ?? 0)
            + (group.outcomes.created ?? 0) + (group.outcomes.replayed ?? 0);
          const issues = (group.outcomes.unavailable ?? 0) + (group.outcomes.timeout ?? 0);
          return { key: `${group.scope}:${group.tool}`, cells: [
            <>{label(group.scope)}<br />{label(group.tool)}</>, show(group.recorded),
            Object.entries(group.outcomes).map(([key, count]) => `${label(key)} ${show(count ?? 0)}`).join(", "),
            share(group.success_share, success, group.recorded), share(group.operational_issue_share, issues, group.recorded),
            show(group.latency_n), show(group.mean_ms), show(group.median_ms), show(group.p95_ms),
          ] };
        })} />}
    </section>
    <section className={card}>
      <h2 className="text-xl font-semibold">Historical provider performance unavailable</h2>
      <p>Provider budgets and permits do not retain complete historical transport or usage records. A unified historical security-event count is also unavailable.</p>
    </section>
  </>;
}
