"""Temporary Phase 17 Part 3.1 profiling harness (not part of the suite)."""

import asyncio
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, time as clock, timedelta, timezone
from math import ceil
from threading import Barrier, Event
from unittest import mock
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg_pool import AsyncConnectionPool

from app.main import app
from app.repositories import admin_analytics
from app.repositories.ticket_jobs import WorkerDatabase
from app.services import rag
from app.ticket_worker import TicketWorker
from tests.browser_providers import BrowserProvider
from tests.conftest import ADMIN_DATABASE_URL, _require_isolated_stack
from tests.phase17_analytics_performance import cleanup, populate
from tests.security_support import create_user, delete_user, user_headers
from tests.test_admin_overview import bearer_accounts, db  # noqa: F401
from tests.test_phase_9_memory import policy  # noqa: F401
from tests.test_phase_12_queue import queue_db  # noqa: F401

ROUNDS = int(os.environ.get("PHASE17_PROFILE_ROUNDS", "20"))
TICKETS = int(os.environ.get("PHASE17_BENCHMARK_TICKETS", "100008"))
FUNCTION = "shoppilot_ticket.admin_analytics(uuid,integer,date,date)"
ARMS = os.environ.get(
    "PHASE17_PROFILE_ARMS", "control,current,noparallel,noparallel-jitoff,workmem32"
).split(",")
LOG = os.environ.get("PHASE17_PROFILE_LOG")


def log(*parts):
    line = " ".join(str(part) for part in parts)
    print(line, flush=True)
    if LOG:
        with open(LOG, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")


@pytest.fixture
def writers(bearer_accounts):
    _, reader = bearer_accounts
    with ExitStack() as cleanup_users:
        users = [reader]
        for _ in range(3):
            user = create_user()
            cleanup_users.callback(delete_user, user)
            users.append((user.id, user_headers(user.access_token)))
        yield users


def clear_cooldown(conn):
    conn.execute("delete from shoppilot_guardrail.request_windows where operation='admin_analytics'")


def db_stats(conn):
    row = conn.execute(
        """
        select blks_read, blks_hit, temp_files, temp_bytes, xact_commit, xact_rollback,
            tup_returned, tup_fetched, deadlocks
        from pg_stat_database where datname = current_database()
        """
    ).fetchone()
    keys = ("blks_read", "blks_hit", "temp_files", "temp_bytes",
            "xact_commit", "xact_rollback", "tup_returned", "tup_fetched", "deadlocks")
    return dict(zip(keys, row))


def inner_query(conn, days):
    definition = conn.execute("select pg_get_functiondef(%s::regprocedure)", (FUNCTION,)).fetchone()[0]
    inner = definition.split("    return (\n", 1)[1].rsplit("\n    );", 1)[0]
    today, now = conn.execute("select (statement_timestamp() at time zone 'UTC')::date, statement_timestamp()").fetchone()
    first_day, last_bound = today - timedelta(days=days), today
    values = {
        "today": today, "first_day": first_day, "last_bound": last_bound,
        "start_at": conn.execute("select %s::date::timestamptz", (first_day,)).fetchone()[0],
        "end_at": min(datetime.combine(last_bound, clock.min, tzinfo=timezone.utc), now),
        "snapshot_at": now, "worker_start": None, "p_days": days,
    }
    values["worker_start"] = max(values["start_at"], now - timedelta(hours=720))
    tokens = re.compile(r"'(?:''|[^'])*'|\b(?:" + "|".join(values) + r")\b")
    return tokens.sub(lambda m: (
        sql.Literal(values[m[0]]).as_string(conn) if m[0] in values else m[0]
    ), inner)


def summarize(node, depth=0, out=None):
    out = out if out is not None else []
    out.append({
        "depth": depth, "node": node["Node Type"],
        "relation": node.get("Relation Name") or node.get("CTE Name"),
        "total_ms": round(node["Actual Total Time"], 1) if node.get("Actual Total Time") is not None else None,
        "rows": node.get("Actual Rows"), "loops": node.get("Actual Loops"),
        "hit": node.get("Shared Hit Blocks"), "read": node.get("Shared Read Blocks"),
        "temp": node.get("Temp Written Blocks"), "sort": node.get("Sort Method"),
    })
    for child in node.get("Plans", []):
        summarize(child, depth + 1, out)
    return out


def plan_profile(conn, settings=None):
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as admin:
        admin.execute("set statement_timeout='120s'")
        for (setting,) in conn.execute(
                "select unnest(proconfig) from pg_proc where oid=%s::regprocedure", (FUNCTION,)).fetchall():
            key, value = setting.split("=", 1)
            admin.execute("select set_config(%s,%s,false)", (key, str(value).strip("\x27")))
        for key, value in (settings or {}).items():
            admin.execute("select set_config(%s,%s,false)", (key, str(value).strip("'")))
        statement = inner_query(admin, 30)
        plan = admin.execute("explain (analyze, buffers, settings, format json) " + statement).fetchone()[0][0]
        log(f"PLAN planning={plan['Planning Time']:.1f}ms execution={plan['Execution Time']:.1f}ms "
              f"jit={plan.get('JIT')}")
        for item in summarize(plan["Plan"]):
            if item["node"] in ("Gather", "Aggregate", "Sort", "Hash", "Seq Scan", "Bitmap Heap Scan",
                                "Nested Loop", "Hash Join", "Merge Join", "Index Scan") and (
                    item["depth"] < 8 or (item.get("temp") or 0) > 0):
                log("PLAN", "  " * item["depth"], item)


def monitor(conn, stop, out):
    samples = 0
    waits, states, active = Counter(), Counter(), []
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as observer:
        observer.execute("set statement_timeout='1s'")
        while not stop.is_set():
            rows = observer.execute(
                """
                select coalesce(wait_event_type, 'cpu'), state, count(*)
                from pg_stat_activity where datname = current_database()
                  and pid <> pg_backend_pid() and backend_type = 'client backend'
                group by 1, 2
                """
            ).fetchall()
            samples += 1
            running = 0
            for wait, state, count in rows:
                if state == "active":
                    running += count
                    waits[wait] += count
                states[state or "null"] += count
            active.append(running)
            stop.wait(0.025)
    out.update(samples=samples, waits=dict(waits), states=dict(states),
               mean_active=round(statistics.mean(active), 2) if active else 0,
               max_active=max(active, default=0))


def run_arm(client, conn, worker_dsn, writers, accounts, *, mixed, settings, original):
    (_, admin), (customer_id, customer) = accounts
    writer_ids = [actor for actor, _ in writers]
    tag = "Phase 17 profile " + str(uuid4())
    metrics = defaultdict(list)
    started = [Event() for _ in range(ROUNDS)]
    acknowledgement = []

    if settings:
        conn.execute(f"alter function {FUNCTION} set " + ", ".join(
            f"{key} = {value}" for key, value in settings.items()))
        plan_profile(conn, settings)
    try:
        def request(label, method, path, headers, expected, payload=None):
            begin = time.perf_counter()
            response = client.request(method, path, headers=headers, json=payload)
            metrics[label].append((time.perf_counter() - begin) * 1000)
            assert response.status_code == expected, (label, response.status_code, response.text[:120])
            return response.json()

        class OrderClassifier:
            def generate_memory(self, *_args, **_kwargs):
                return '{"issue":"order"}'

        class Acknowledging(WorkerDatabase):
            async def call(self, statement, *parameters, before_commit=None):
                result = await super().call(statement, *parameters, before_commit=before_commit)
                if statement == "SELECT shoppilot_ticket.complete(%s,%s,%s)" and result and "message_id" in result:
                    acknowledgement.append(result["job_id"])
                return result

        async def worker_async(tick):
            async with AsyncConnectionPool(worker_dsn, min_size=1, max_size=2, open=False) as pool:
                await pool.wait()
                worker_db = Acknowledging(pool)
                worker = TicketWorker(worker_db, OrderClassifier(), None)
                try:
                    for index in range(ROUNDS):
                        tick(index)
                        chain = time.perf_counter()
                        _, writer = writers[index % len(writers)]
                        request("ticket creation", "POST", "/tickets", writer, 201, {
                            "subject": tag, "client_request_id": str(uuid4()),
                        })
                        begin = time.perf_counter()
                        assert await worker.once() and worker.counts["completed"] == index + 1
                        metrics["worker processing"].append((time.perf_counter() - begin) * 1000)
                        metrics["business write chain"].append((time.perf_counter() - chain) * 1000)
                finally:
                    await worker.limiters.aclose()

        def worker(tick):
            asyncio.run(worker_async(tick),
                        loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None)

        def reads(tick):
            for index in range(ROUNDS):
                tick(index)
                if index % 3 == 0:
                    request("RAG", "POST", "/rag/query", customer, 200,
                            {"query": "What is the return policy?"})
                request("orders", "GET", "/orders", customer, 200)
                request("tickets", "GET", "/tickets", customer, 200)
                request("chat history", "GET", f"/conversations/{conversation}/messages", customer, 200)

        def analytics():
            for index in range(ROUNDS):
                barrier.wait()
                clear_cooldown(conn)
                try:
                    request("analytics", "GET", "/admin/analytics?range=30d", admin, 200)
                except BaseException as exc:
                    log(f"ANALYTICS FAILURE round={index} {exc!r}")
                    raise

        barrier = Barrier(3 if mixed else 2, timeout=30)

        def tick(index):
            barrier.wait()
            if mixed:
                assert started[index].wait(12), f"analytics did not start in round {index + 1}"

        original_snapshot = admin_analytics.snapshot

        async def snapshot(*args):
            index = len(metrics["analytics SQL"])
            if index < ROUNDS:
                started[index].set()
            begin = time.perf_counter()
            try:
                return await original_snapshot(*args)
            finally:
                metrics["analytics SQL"].append((time.perf_counter() - begin) * 1000)

        stop, observed = Event(), {}
        app.dependency_overrides[rag.get_query_embedding_provider] = BrowserProvider
        app.dependency_overrides[rag.get_generation_provider] = BrowserProvider
        try:
            with mock.patch.object(admin_analytics, "snapshot", snapshot), \
                    ThreadPoolExecutor(max_workers=4) as pool:
                watcher = pool.submit(monitor, conn, stop, observed)
                try:
                    tasks = [pool.submit(reads, tick), pool.submit(worker, tick)]
                    if mixed:
                        tasks.append(pool.submit(analytics))
                    for task in tasks:
                        try:
                            task.result()
                        except BaseException as exc:
                            log(f'TASK FAILURE {exc!r}')
                            for pending in tasks:
                                if pending is not task and pending.done() and pending.exception():
                                    log(f'OTHER TASK FAILURE {pending.exception()!r}')
                            raise
                finally:
                    stop.set()
                    watcher.result(timeout=5)
        finally:
            app.dependency_overrides.pop(rag.get_query_embedding_provider, None)
            app.dependency_overrides.pop(rag.get_generation_provider, None)
    finally:
        if settings:
            conn.execute(f"alter function {FUNCTION} reset all")
        conn.execute(original)

    persisted = conn.execute(
        "select count(*) from public.tickets where customer_id=any(%s::uuid[]) and subject=%s",
        (writer_ids, tag),
    ).fetchone()[0]
    log(f"ARM tag={tag} mixed={mixed} settings={settings} persisted={persisted}/{ROUNDS} "
          f"acked={len(acknowledgement)} activity={observed}")
    return metrics, tag


conversation = None


def test_profile_part31(client, bearer_accounts, writers, queue_db):  # noqa: F811
    _require_isolated_stack()
    global conversation
    conn, worker_dsn = queue_db
    (_, _admin), (customer_id, _customer) = bearer_accounts
    tags = []
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as admin:
        with admin.transaction():
            admin.execute("set local statement_timeout='300s'")
            populate(admin, TICKETS)
        plan_profile(admin)
        conversation = admin.execute(
            "insert into public.conversations(user_id) values (%s) returning id", (customer_id,)
        ).fetchone()[0]
        original = admin.execute("select pg_get_functiondef(%s::regprocedure)", (FUNCTION,)).fetchone()[0]
        results = {}
        try:
            for arm in ARMS:
                mixed, settings = {
                    "control": (False, None), "current": (True, None),
                    "noparallel": (True, {"max_parallel_workers_per_gather": 0}),
                    "jitoff": (True, {"jit": "off"}),
                    "noparallel-jitoff": (True, {"max_parallel_workers_per_gather": 0, "jit": "off"}),
                    "workmem32": (True, {"work_mem": "'32MB'"}),
                }[arm]
                # Disposable stack: clear every Phase 14 window so the ticket-creation
                # lane does not exhaust its per-actor limit across arms.
                admin.execute("delete from shoppilot_guardrail.request_windows")
                before = db_stats(admin)
                began = time.perf_counter()
                metrics, tag = run_arm(client, admin, worker_dsn, writers, bearer_accounts,
                                       mixed=mixed, settings=settings, original=original)
                elapsed = time.perf_counter() - began
                after = db_stats(admin)
                tags.append(tag)
                log(f"ARM {arm} wall={elapsed:.2f}s deltas="
                      f"{ {key: after[key] - before[key] for key in after} }")
                for name in sorted(metrics):
                    values = metrics[name]
                    log(f"{arm} {name}: n={len(values)} median={statistics.median(values):.2f} "
                          f"p95={sorted(values)[ceil(len(values) * .95) - 1]:.2f} max={max(values):.2f}")
                results[arm] = metrics
            control = results["control"]["business write chain"]
            base = len(control) / (sum(control) / 1000)
            for arm, metrics in results.items():
                chains = metrics["business write chain"]
                rate = len(chains) / (sum(chains) / 1000)
                log(f"RATIO {arm}: {rate:.2f}/{base:.2f} = {rate / base:.1%}; added p95 "
                      f"{sorted(chains)[ceil(len(chains) * .95) - 1] - sorted(control)[ceil(len(control) * .95) - 1]:+.2f} "
                      f"added p99 {sorted(chains)[ceil(len(chains) * .99) - 1] - sorted(control)[ceil(len(control) * .99) - 1]:+.2f}")
        finally:
            admin.execute(original)
            clear_cooldown(admin)
            for tag in tags:
                admin.execute("delete from public.audit_logs a using public.tickets t "
                              "where a.metadata->>'ticket_id'=t.id::text and t.subject=%s", (tag,))
                admin.execute("delete from public.escalations e using public.tickets t "
                              "where e.ticket_id=t.id and t.subject=%s", (tag,))
                admin.execute("delete from public.ticket_messages m using public.tickets t "
                              "where m.ticket_id=t.id and t.subject=%s", (tag,))
                admin.execute("delete from shoppilot_ticket.jobs j using public.tickets t "
                              "where j.ticket_id=t.id and t.subject=%s", (tag,))
                admin.execute("delete from public.tickets where subject=%s", (tag,))
            admin.execute("delete from public.conversations where id=%s", (conversation,))
            cleanup(admin)
