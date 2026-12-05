"""Run-owned populated analytics benchmark (pytest imports it only by explicit path).

The Phase 17 analytics read is an on-demand aggregate over the source tables.
The budgets below are the approved analytics-only limits, not a regression
baseline for unrelated endpoints.
"""

import asyncio
import os
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from math import ceil
from threading import Barrier, Event
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from app import db as database
from app.main import app
from app.repositories import admin_analytics
from app.repositories.ticket_jobs import WorkerDatabase
from app.services import rag
from app.ticket_worker import TicketWorker
from tests.browser_providers import BrowserProvider
from tests.conftest import ADMIN_DATABASE_URL, API_DATABASE_URL, TEST_USERS, _require_isolated_stack
from tests.security_support import create_user, delete_user, user_headers
from tests.test_admin_overview import bearer_accounts, db  # noqa: F401
from tests.test_phase_9_memory import policy  # noqa: F401
from tests.test_phase_12_queue import queue_db  # noqa: F401

ACTOR = TEST_USERS["admin"]
CUSTOMER = TEST_USERS["customer"]
CALL = "select shoppilot_ticket.admin_analytics(%s, %s, %s, %s)::text"
SAMPLES = int(os.environ.get("PHASE17_BENCHMARK_SAMPLES", "20"))
TICKETS = int(os.environ.get("PHASE17_BENCHMARK_TICKETS", "100008"))
SQL_P95_BUDGET_MS = 5_000
HTTP_P95_BUDGET_MS = 15_000


def clear_cooldown(conn):
    conn.execute("delete from shoppilot_guardrail.request_windows where operation='admin_analytics'")


def populate(conn, tickets):
    conn.execute(
        """
        create temporary table generated_tickets as
        select gen_random_uuid() as id, n,
            date_trunc('day', statement_timestamp() at time zone 'UTC') at time zone 'UTC'
            - make_interval(days => case when mod(n, 10) < 4 then mod(n, 21) + 1 else mod(n, 360) + 91 end)
            + make_interval(secs => mod(n, 86399)) as at
        from generate_series(1, %s) n
        """, (tickets,),
    )
    conn.execute(
        """
        insert into public.tickets(id, customer_id, subject, created_at, ai_scheduling_required)
        select id, %s, 'Phase 17 synthetic benchmark', at, false from generated_tickets
        """, (CUSTOMER,),
    )
    conn.execute(
        """
        insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,created_at,available_at,
            started_at,completed_at,attempt_count,outcome,outcome_digest)
        select id, generation, case generation when 1 then 'created' else 'historical' end,
            'succeeded', at, at, at, at + interval '10 minutes', 1,
            case when mod(n, 2) = 0 and generation = 1 then 'escalated' else 'resolved' end, sha256('benchmark'::bytea)
        from generated_tickets cross join generate_series(1, 2) generation
        """,
    )
    conn.execute(
        """
        insert into public.escalations(ticket_id,ticket_job_id,type,proposed_action,created_at,status)
        select j.ticket_id,j.id,'verify_facts','{}',j.completed_at,'pending'
        from shoppilot_ticket.jobs j join generated_tickets g on g.id=j.ticket_id
        where j.outcome='escalated'
        """
    )
    conn.execute(
        """
        insert into public.ticket_messages(ticket_id,sender_type,content,ai_job_id,created_at)
        select j.ticket_id,'ai','Benchmark reply',j.id,j.completed_at
        from shoppilot_ticket.jobs j join generated_tickets g on g.id=j.ticket_id
        """
    )
    conn.execute(
        """
        insert into public.tool_runs(ticket_job_id,job_attempt,job_ordinal,tool_name,
            created_at,completed_at,status,result,latency_ms)
        select j.id,1,1,'get_order',j.completed_at,j.completed_at,'success','{"outcome":"ok"}',12
        from shoppilot_ticket.jobs j join generated_tickets g on g.id=j.ticket_id
        where j.generation=1
        """
    )
    conn.execute(
        """
        insert into public.audit_logs(actor_type,action,resource,created_at,metadata)
        select 'ai','ticket.ai_outcome','public.tickets',j.completed_at,
            jsonb_build_object('ticket_id',j.ticket_id,'job_id',j.id,'message_id',m.id,
                'previous_status','in_progress','new_status',j.outcome)
        from shoppilot_ticket.jobs j join generated_tickets g on g.id=j.ticket_id
        join public.ticket_messages m on m.ai_job_id=j.id
        """
    )
    conn.execute(
        """
        insert into public.audit_logs(actor_type,action,resource,created_at,metadata)
        select 'system', case when entry < 3 then 'ticket_job.claimed' else 'ticket_job.retried' end,
            'shoppilot_ticket.jobs',g.at,
            jsonb_strip_nulls(jsonb_build_object('ticket_id',g.id,'job_id',j.id,
                'code',case when entry >= 3 then 'provider_transport' end))
        from generated_tickets g join shoppilot_ticket.jobs j on j.ticket_id=g.id and j.generation=1
        cross join generate_series(1,8) entry
        """
    )
    conn.execute("create temporary table generated_chats as select gen_random_uuid() as id,n,at from generated_tickets")
    conn.execute(
        "insert into public.conversations(id,user_id,created_at) select id,%s,at from generated_chats",
        (CUSTOMER,),
    )
    # Refresh stats before the bulk child inserts plan their foreign-key probes.
    conn.execute("analyze public.conversations")
    conn.execute(
        """
        create temporary table sent as
        select gen_random_uuid() as id, c.id as conversation_id, at
        from generated_chats c cross join generate_series(1,2)
        """
    )
    conn.execute(
        """
        insert into public.messages(id,conversation_id,role,client_message_id,content,created_at)
        select id,conversation_id,'user',gen_random_uuid(),'Benchmark chat question',at from sent
        """
    )
    conn.execute("analyze public.messages")
    conn.execute(
        """
        insert into public.messages(conversation_id,role,reply_to_message_id,content,created_at)
        select conversation_id,'assistant',id,'Benchmark chat reply',at from sent
        """
    )
    conn.execute(
        """
        insert into public.messages(conversation_id,role,client_message_id,content,created_at)
        select id,'user',gen_random_uuid(),'Benchmark unanswered question',at from generated_chats
        """
    )
    conn.execute(
        """
        insert into public.tool_runs(conversation_id,tool_name,created_at,completed_at,status,result,latency_ms)
        select id,'search_products',at,at,'success','{"outcome":"ok"}',10
        from generated_chats cross join generate_series(1,3) sample where sample < 3 or n % 2 = 0
        """
    )
    for table in ("tickets", "audit_logs", "escalations", "messages", "conversations", "tool_runs",
                  "shoppilot_ticket.jobs", "ticket_messages"):
        conn.execute(f"analyze {table}")
        print(f"{table}: {conn.execute(f'select count(*) from {table}').fetchone()[0]}", flush=True)


def cleanup(conn):
    with conn.transaction():
        conn.execute("delete from public.ticket_messages m using generated_tickets t where m.ticket_id=t.id")
        conn.execute("delete from public.escalations e using generated_tickets t where e.ticket_id=t.id")
        conn.execute("delete from shoppilot_ticket.jobs j using generated_tickets t where j.ticket_id=t.id")
        conn.execute("delete from public.tickets p using generated_tickets t where p.id=t.id")
        conn.execute("delete from public.audit_logs a using generated_tickets t where a.metadata->>'ticket_id'=t.id::text")
        conn.execute("delete from public.conversations p using generated_chats c where p.id=c.id")


def timings(label, operation, sample_count=SAMPLES, *, before_sample=None):
    samples = []
    for _ in range(sample_count + 1):
        if before_sample:
            before_sample()
        before = time.perf_counter()
        failure = None
        try:
            operation()
        except (psycopg.Error, AssertionError) as exc:
            failure = getattr(exc, "sqlstate", None) or str(exc)
        samples.append(((time.perf_counter() - before) * 1000, failure))
    warmup, *measured = samples
    ordered = sorted(ms for ms, _ in measured)
    p95 = ordered[ceil(len(ordered) * 0.95) - 1]
    print(f"{label}: warmup={(round(warmup[0], 2), warmup[1])}; "
          f"samples={[(round(ms, 2), error) for ms, error in measured]}; "
          f"median={statistics.median(ordered):.2f}; p95={p95:.2f}; "
          f"max={ordered[-1]:.2f}; timeouts={sum(error in ('57014', 'HTTP 504') for _, error in samples)}; "
          f"failures={sum(error is not None for _, error in samples)}", flush=True)
    return float("inf") if any(error is not None for _, error in samples) else p95


def test_profile(client, bearer_accounts):
    _require_isolated_stack()
    (admin_id, admin), _ = bearer_accounts
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        print(conn.execute("select version(), current_setting('shared_buffers'), current_setting('work_mem')").fetchone())
        try:
            with conn.transaction():
                conn.execute("set local statement_timeout='300s'")
                populate(conn, TICKETS)
            indexes = conn.execute(
                """
                select schemaname, tablename, indexdef from pg_indexes
                where (schemaname, tablename) in (
                      ('public', 'tickets'), ('public', 'audit_logs'), ('public', 'escalations'),
                      ('public', 'messages'), ('public', 'conversations'), ('public', 'feedback'),
                      ('public', 'tool_runs'), ('public', 'ticket_messages'), ('shoppilot_ticket', 'jobs'),
                      ('shoppilot_ticket', 'ticket_operations'), ('shoppilot_ticket', 'escalation_decisions')
                   ) order by schemaname, tablename, indexname
                """,
            ).fetchall()
            print(f"Benchmark indexes: {indexes}", flush=True)

            with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
                api.execute("set statement_timeout='10s'")
                results = {}
                for days in (1, 7, 30):
                    label = f"{days}d"
                    args = (admin_id, days, None, None)
                    sizes = []

                    def http():
                        response = client.get("/admin/analytics", headers=admin, params={"range": label})
                        assert response.status_code == 200, f"HTTP {response.status_code}"
                        payload = response.json()
                        assert payload["range"]["selection"] == label and len(payload["daily"]) == days
                        sizes.append(len(response.content))

                    results[label] = (
                        timings(f"{label} SQL", lambda: api.execute(CALL, args).fetchone()),
                        timings(f"{label} authenticated HTTP", http, before_sample=lambda: clear_cooldown(conn)),
                    )
                    print(f"{label} response bytes by successful attempt: {sizes}", flush=True)
                for days in (1, 7, 30):
                    if results[f"{days}d"][0] != float("inf"):
                        plan = api.execute(
                            "explain (analyze, buffers, settings, format json) " + CALL,
                            (admin_id, days, None, None),
                        ).fetchone()[0]
                        print(f"{days}d installed function plan: {plan}", flush=True)
                assert all(
                    sql <= SQL_P95_BUDGET_MS and http <= HTTP_P95_BUDGET_MS
                    for label, (sql, http) in results.items()
                ), results
        finally:
            if conn.execute("select to_regclass('pg_temp.generated_tickets')").fetchone()[0]:
                cleanup(conn)
                conn.execute("drop table if exists pg_temp.sent")
                conn.execute("drop table if exists pg_temp.generated_chats")
                conn.execute("drop table if exists pg_temp.generated_tickets")
            clear_cooldown(conn)


@pytest.fixture
def ticket_writers(bearer_accounts):
    _, reader = bearer_accounts
    # Four real accounts keep the 40 writes within the existing per-customer quota.
    with ExitStack() as cleanup_users:
        writers = [reader]
        for _ in range(3):
            user = create_user()
            cleanup_users.callback(delete_user, user)
            writers.append((user.id, user_headers(user.access_token)))
        yield writers


def test_paired_mixed_workload(queue_db, client, bearer_accounts, ticket_writers, policy, monkeypatch):
    conn, worker_dsn = queue_db
    (_, admin), (customer_id, customer) = bearer_accounts
    writer_ids = [actor for actor, _ in ticket_writers]
    token = str(uuid4())
    tag = "Phase 17 mixed workload " + token
    metrics = defaultdict(list)
    original_checkout = database._record_checkout
    original_snapshot = admin_analytics.snapshot
    rounds = 20
    sql_started = [Event() for _ in range(rounds)]
    intervals = defaultdict(list)
    acknowledgements = []

    def checkout(seconds):
        original_checkout(seconds)
        metrics["checkout"].append(seconds * 1000)

    async def snapshot(*args):
        started = time.perf_counter()
        index = len(intervals["analytics SQL"])
        if index < rounds:
            sql_started[index].set()
        try:
            return await original_snapshot(*args)
        finally:
            ended = time.perf_counter()
            metrics["analytics SQL"].append((ended - started) * 1000)
            intervals["analytics SQL"].append((started, ended))

    monkeypatch.setattr(database, "_record_checkout", checkout)
    monkeypatch.setattr(admin_analytics, "snapshot", snapshot)
    monkeypatch.setitem(app.dependency_overrides, rag.get_query_embedding_provider, BrowserProvider)
    monkeypatch.setitem(app.dependency_overrides, rag.get_generation_provider, BrowserProvider)

    def request(label, method, path, headers, expected, payload=None):
        started = time.perf_counter()
        response = client.request(method, path, headers=headers, json=payload)
        ended = time.perf_counter()
        metrics[label].append((ended - started) * 1000)
        intervals[label].append((started, ended))
        print(f"{label}: {response.status_code} {metrics[label][-1]:.2f} ms", flush=True)
        assert response.status_code == expected, (label, response.status_code, response.text[:100])
        return response.json()

    def customer_reads(tick):
        for index in range(rounds):
            tick(index)
            if index % 3 == 0:
                answer = request("RAG", "POST", "/rag/query", customer, 200, {"query": "What is the return policy?"})
                assert [item["chunk_id"] for item in answer["citations"]] == [str(policy[1])]
            request("orders", "GET", "/orders", customer, 200)
            request("tickets", "GET", "/tickets", customer, 200)
            request("chat history", "GET", f"/conversations/{conversation}/messages", customer, 200)

    class OrderClassifier:
        def generate_memory(self, *_args, **_kwargs):
            return '{"issue":"order"}'

    class AcknowledgingWorkerDatabase(WorkerDatabase):
        async def call(self, statement, *parameters, before_commit=None):
            result = await super().call(statement, *parameters, before_commit=before_commit)
            if statement == "SELECT shoppilot_ticket.complete(%s,%s,%s)" and result and "message_id" in result:
                self.publication = (result["job_id"], result["status"], result["message_id"], result["escalation_id"])
            return result

    async def worker_writes_async(tick):
        async with AsyncConnectionPool(worker_dsn, min_size=1, max_size=2, open=False) as pool:
            await pool.wait()
            worker_db = AcknowledgingWorkerDatabase(pool)
            worker = TicketWorker(worker_db, OrderClassifier(), None)
            try:
                for index in range(rounds):
                    tick(index)
                    chain_started = time.perf_counter()
                    _, writer = ticket_writers[index % len(ticket_writers)]
                    created = request("ticket creation", "POST", "/tickets", writer, 201, {
                        "subject": tag, "client_request_id": str(uuid4()),
                    })
                    started = time.perf_counter()
                    assert await worker.once() and worker.counts["completed"] == index + 1, dict(worker.counts)
                    ended = time.perf_counter()
                    intervals["worker processing"].append((started, ended))
                    metrics["worker processing"].append((ended - started) * 1000)
                    metrics["business write chain"].append((ended - chain_started) * 1000)
                    acknowledgements.append((created["id"], *worker_db.publication))
            finally:
                await worker.limiters.aclose()

    def worker_writes(tick):
        asyncio.run(worker_writes_async(tick), loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None)

    def sequential_analytics():
        for _ in range(rounds):
            barrier.wait()
            clear_cooldown(conn)
            request("analytics total", "GET", "/admin/analytics?range=30d", admin, 200)

    def observe_locks(ready, stop):
        waits = []
        previous = set()
        last = None
        longest_gap = 0.0
        with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as observer:
            observer.execute("set statement_timeout='1s'")
            while True:
                rows = observer.execute(
                    """select statement_timestamp(), l.pid, l.waitstart
                       from (values (1)) sample(n)
                       left join pg_catalog.pg_locks l on not l.granted and l.waitstart is not null"""
                ).fetchall()
                at = rows[0][0]
                if last is not None:
                    longest_gap = max(longest_gap, (at - last).total_seconds() * 1_000)
                current = {(pid, start) for _, pid, start in rows if pid is not None}
                # A disappearing wait ended by this sample, so its elapsed time is an upper bound.
                waits.extend((at - start).total_seconds() * 1_000 for _, start in previous - current)
                if stop.is_set():
                    assert not current, "Lock waits are still outstanding after the workload"
                    return sorted(waits), longest_gap
                previous, last = current, at
                ready.set()
                stop.wait(0.01)

    barrier = Barrier(3, timeout=15)

    def workload(*, mixed):
        metrics.clear()
        intervals.clear()
        arm_barrier = barrier if mixed else Barrier(2, timeout=15)

        def tick(index):
            arm_barrier.wait()
            if mixed:
                assert sql_started[index].wait(15), f"Analytics SQL did not start in round {index + 1}"

        ready, stop = Event(), Event()
        with ThreadPoolExecutor(max_workers=4) as workers:
            monitor = workers.submit(observe_locks, ready, stop)
            try:
                assert ready.wait(5), "Lock monitor did not start"
                tasks = [workers.submit(customer_reads, tick), workers.submit(worker_writes, tick)]
                if mixed:
                    tasks.append(workers.submit(sequential_analytics))
                for task in tasks:
                    task.result()
            finally:
                stop.set()
            waits, gap = monitor.result(timeout=5)
        measured = {
            name: {"p50": statistics.median(values), "p95": sorted(values)[ceil(len(values) * .95) - 1],
                   "p99": sorted(values)[ceil(len(values) * .99) - 1], "max": max(values), "n": len(values)}
            for name, values in metrics.items()
        }
        # Each round offers the same write chain; exclude forced idle time between paired rounds.
        throughput = len(metrics["business write chain"]) / (sum(metrics["business write chain"]) / 1000)
        # The next arm clears the shared intervals; the overlap gate needs this arm's copy.
        return measured, waits, gap, throughput, dict(intervals)

    conversation = conn.execute("insert into public.conversations(user_id) values (%s) returning id",
                                (customer_id,)).fetchone()[0]
    try:
        # Run-owned committed rows let the real API pool and worker see the same corpus.
        with conn.transaction():
            populate(conn, TICKETS)
        clear_cooldown(conn)
        request("analytics total", "GET", "/admin/analytics?range=30d", admin, 200)
        sql_started[0].clear()
        request("orders", "GET", "/orders", customer, 200)
        deadlocks = conn.execute(
            "select deadlocks from pg_stat_database where datname=current_database()",
        ).fetchone()[0]
        if os.environ.get("PHASE17_MIXED_ORDER") == "mixed-first":
            mixed, mixed_waits, mixed_gap, mixed_rate, mixed_intervals = workload(mixed=True)
            baseline, baseline_waits, baseline_gap, baseline_rate, _ = workload(mixed=False)
        else:
            baseline, baseline_waits, baseline_gap, baseline_rate, _ = workload(mixed=False)
            mixed, mixed_waits, mixed_gap, mixed_rate, mixed_intervals = workload(mixed=True)
        print(f"Customer/worker baseline (ms): {baseline}", flush=True)
        print(f"Paired mixed (ms): {mixed}", flush=True)
        lock_p95 = mixed_waits[ceil(len(mixed_waits) * 0.95) - 1] if mixed_waits else 0
        print(f"Observed lock wait upper bounds (ms): baseline {baseline_waits}, mixed {mixed_waits}; "
              f"mixed p95 {lock_p95:.2f}; max sample gaps {baseline_gap:.2f}/{mixed_gap:.2f}", flush=True)
        failed_gates = []
        paired = ("RAG", "orders", "tickets", "chat history", "ticket creation", "worker processing")
        for name in paired:
            overlaps = sum(any(begin < sql_end and sql_begin < end
                               for sql_begin, sql_end in mixed_intervals["analytics SQL"])
                           for begin, end in mixed_intervals[name])
            print(f"{name}: {overlaps}/{len(mixed_intervals[name])} overlapped analytics SQL", flush=True)
            if overlaps != len(mixed_intervals[name]):
                failed_gates.append(f"{name} analytics overlap")
        rate_ratio = mixed_rate / baseline_rate
        print(f"Committed write chains/s: {baseline_rate:.2f} control, {mixed_rate:.2f} mixed; "
              f"{rate_ratio:.1%} of control", flush=True)
        if rate_ratio < 0.9:
            failed_gates.append("write throughput")
        for percentile, limit in (("p95", 10), ("p99", 25)):
            added = mixed["business write chain"][percentile] - baseline["business write chain"][percentile]
            print(f"Added business-write {percentile}: {added:+.2f} ms", flush=True)
            if added > limit:
                failed_gates.append(f"added write {percentile}")
        if mixed["analytics SQL"]["p95"] > SQL_P95_BUDGET_MS:
            failed_gates.append("analytics SQL p95")
        if mixed["analytics total"]["p95"] > HTTP_P95_BUDGET_MS:
            failed_gates.append("authenticated analytics HTTP p95")
        for name in paired:
            old, new = baseline[name]["p95"], mixed[name]["p95"]
            print(f"{name}: delta {new - old:+.2f} ms; ratio {new / old:.2f}x", flush=True)
            if new > max(old * 2, old + 25):
                failed_gates.append(f"paired {name} p95")
        persisted = conn.execute(
            """
            select t.id::text, j.id::text, j.outcome, m.id::text, e.id::text
            from public.tickets t
            join shoppilot_ticket.jobs j on j.ticket_id=t.id and j.status='succeeded'
            join public.ticket_messages m on m.ai_job_id=j.id and m.ticket_id=t.id and not m.is_internal
            left join public.escalations e on e.ticket_job_id=j.id and e.ticket_id=t.id
            where t.customer_id=any(%s::uuid[]) and t.subject=%s order by t.id
            """, (writer_ids, tag),
        ).fetchall()
        deadlocks_after = conn.execute(
            "select deadlocks from pg_stat_database where datname=current_database()",
        ).fetchone()[0]
        matched = set(acknowledgements) & set(persisted)
        print(f"Persisted tickets and acknowledged worker publications: {len(matched)}/{len(acknowledgements)}; "
              f"deadlocks: {deadlocks_after - deadlocks}", flush=True)
        if len(persisted) != 2 * rounds or len(matched) != 2 * rounds or len(acknowledgements) != 2 * rounds:
            failed_gates.append("acknowledged writes")
        if deadlocks_after != deadlocks:
            failed_gates.append("deadlocks")
        if max(lock_p95, mixed_gap) > 50:
            failed_gates.append("lock-wait p95 failed or sampling could not verify it")
        assert not failed_gates, failed_gates
        clear_cooldown(conn)
        with conn.transaction():
            conn.execute("select pg_advisory_xact_lock(1717, 1)")
            request("analytics saturated", "GET", "/admin/analytics", admin, 503)
            request("orders", "GET", "/orders", customer, 200)
        clear_cooldown(conn)
        request("analytics recovered", "GET", "/admin/analytics", admin, 200)
    finally:
        conn.execute("delete from public.conversations where id=%s", (conversation,))
        if conn.execute("select to_regclass('pg_temp.generated_tickets')").fetchone()[0]:
            cleanup(conn)
        conn.execute(
            "delete from public.audit_logs a using public.tickets t "
            "where a.metadata->>'ticket_id'=t.id::text and t.customer_id=any(%s::uuid[]) and t.subject=%s",
            (writer_ids, tag),
        )
        conn.execute(
            "delete from public.escalations e using public.tickets t "
            "where e.ticket_id=t.id and t.customer_id=any(%s::uuid[]) and t.subject=%s",
            (writer_ids, tag),
        )
        conn.execute(
            "delete from public.ticket_messages m using public.tickets t "
            "where m.ticket_id=t.id and t.customer_id=any(%s::uuid[]) and t.subject=%s",
            (writer_ids, tag),
        )
        conn.execute(
            "delete from shoppilot_ticket.jobs j using public.tickets t "
            "where j.ticket_id=t.id and t.customer_id=any(%s::uuid[]) and t.subject=%s", (writer_ids, tag),
        )
        conn.execute("delete from public.tickets where customer_id=any(%s::uuid[]) and subject=%s", (writer_ids, tag))
        clear_cooldown(conn)
        if conn.execute("select to_regclass('pg_temp.generated_tickets')").fetchone()[0]:
            conn.execute("drop table if exists pg_temp.sent")
            conn.execute("drop table if exists pg_temp.generated_chats")
            conn.execute("drop table if exists pg_temp.generated_tickets")
