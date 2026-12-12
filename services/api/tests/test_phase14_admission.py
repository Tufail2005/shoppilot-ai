"""Durable guardrails tested as the application and restricted worker roles."""

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.core.provider_budget import SharedProviderBudget
from app.core.provider_retry import KIND_RATE_LIMITED, KIND_TIMEOUT, KIND_TRANSIENT, ProviderCallError, RetryPolicy
from app.services.generation import GenerationError, GeminiGenerationProvider
from tests.conftest import API_DATABASE_URL, TEST_USERS
from tests.test_generation_units import _prompt
from tests.test_phase_12_queue import queue_db


def _rate(dsn, operation, actor):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            "select shoppilot_guardrail.admit_request(%s::shoppilot_guardrail.request_class,%s)",
            (operation, actor),
        ).fetchone()[0]


def test_limits_shared_by_independent_connections_and_isolate_identity_and_class(queue_db):
    admin, _ = queue_db
    actor = TEST_USERS["customer"]
    admin.execute("delete from shoppilot_guardrail.request_windows where actor=%s", (actor,))
    admin.execute("update shoppilot_guardrail.request_policy set request_limit=2 where operation='chat_attempt'")
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(lambda _: _rate(API_DATABASE_URL, "chat_attempt", actor), range(8)))
        assert results.count(0) == 2
        assert all(1 <= seconds <= 60 for seconds in results if seconds)
        assert _rate(API_DATABASE_URL, "chat_attempt", actor) > 0
        assert _rate(API_DATABASE_URL, "chat_attempt", TEST_USERS["carol"]) == 0
        assert _rate(API_DATABASE_URL, "rag_query", actor) == 0
        assert _rate(API_DATABASE_URL, "chat_attempt", uuid4()) == -1
        admin.execute(
            "update shoppilot_guardrail.request_windows set expires_at=clock_timestamp()-interval '2 hours' "
            "where operation='chat_attempt' and actor=%s", (actor,),
        )
        assert _rate(API_DATABASE_URL, "chat_attempt", actor) == 0
        assert admin.execute(
            "select not exists(select 1 from shoppilot_guardrail.request_windows where expires_at<clock_timestamp())"
        ).fetchone()[0]
    finally:
        admin.execute("update shoppilot_guardrail.request_policy set request_limit=60 where operation='chat_attempt'")


def test_public_rate_limit_ignores_untrusted_proxy_header(queue_db, client):
    admin, _ = queue_db
    admin.execute(
        "update shoppilot_guardrail.request_policy set request_limit=1,window_seconds=3600 "
        "where operation='public_catalog'"
    )
    try:
        assert client.get("/products", headers={"X-Forwarded-For": "192.0.2.10"}).status_code == 200
        response = client.get("/products", headers={"X-Forwarded-For": "198.51.100.44"})
        assert response.status_code == 429
        assert 1 <= int(response.headers["Retry-After"]) <= 3600
        assert "198.51.100.44" not in response.text
    finally:
        admin.execute(
            "update shoppilot_guardrail.request_policy set request_limit=300,window_seconds=60 "
            "where operation='public_catalog'"
        )


def test_rate_limit_persists_across_process_exit(queue_db):
    admin, _ = queue_db
    customer = TEST_USERS["customer"]
    code = """
import os, psycopg, sys
with psycopg.connect(os.environ['TEST_DATABASE_URL']) as conn:
    print(conn.execute("select shoppilot_guardrail.admit_request('chat_attempt',%s)", (sys.argv[1],)).fetchone()[0])
"""
    admin.execute(
        "update shoppilot_guardrail.request_policy set request_limit=1,window_seconds=3600 where operation='chat_attempt'"
    )
    try:
        results = [
            int(subprocess.check_output([sys.executable, "-B", "-c", code, customer], env=os.environ))
            for _ in range(2)
        ]
        assert results[0] == 0 and 1 <= results[1] <= 3600
    finally:
        admin.execute(
            "update shoppilot_guardrail.request_policy set request_limit=60,window_seconds=60 where operation='chat_attempt'"
        )


def test_queue_capacity_and_committed_replay_have_no_partial_mutation(queue_db, customer_client):
    admin, _ = queue_db
    admin.execute("update shoppilot_guardrail.queue_policy set global_limit=1,customer_limit=1")
    payload = {"subject": "Phase 14 capacity", "client_request_id": str(uuid4())}
    blocked = {"subject": "Unrelated capacity overflow probe", "client_request_id": str(uuid4())}
    ticket = None
    try:
        accepted = customer_client.post("/tickets", json=payload)
        assert accepted.status_code == 201
        ticket = accepted.json()["id"]
        assert customer_client.post("/tickets", json=payload).json()["id"] == ticket
        rejected = customer_client.post("/tickets", json=blocked)
        assert rejected.status_code == 503
        assert rejected.headers["Retry-After"] == "5"
        assert admin.execute(
            "select count(*) from public.tickets where subject=%s", (payload["subject"],),
        ).fetchone()[0] == 1
        assert admin.execute(
            "select used from shoppilot_guardrail.request_windows where operation='ticket_create' and actor=%s",
            (TEST_USERS["customer"],),
        ).fetchone()[0] == 1
    finally:
        if ticket:
            admin.execute("delete from shoppilot_ticket.jobs where ticket_id=%s", (ticket,))
            admin.execute("delete from public.audit_logs where metadata->>'ticket_id'=%s", (ticket,))
            admin.execute("delete from public.tickets where id=%s", (ticket,))
        admin.execute("update shoppilot_guardrail.queue_policy set global_limit=256,customer_limit=32")


def test_concurrent_ticket_creations_share_customer_capacity(queue_db, customer_client):
    admin, _ = queue_db
    admin.execute("update shoppilot_guardrail.queue_policy set global_limit=4,customer_limit=1")
    ticket = None
    try:
        subjects = ("Shipping delay inquiry", "Damaged packaging report")

        def create(index):
            return customer_client.post("/tickets", json={
                "subject": subjects[index], "client_request_id": str(uuid4()),
            })

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(create, range(2)))
        assert sorted(response.status_code for response in responses) == [201, 503]
        ticket = next(response.json()["id"] for response in responses if response.status_code == 201)
        assert admin.execute("select count(*) from shoppilot_ticket.jobs").fetchone()[0] == 1
    finally:
        if ticket:
            admin.execute("delete from shoppilot_ticket.jobs where ticket_id=%s", (ticket,))
            admin.execute("delete from public.audit_logs where metadata->>'ticket_id'=%s", (ticket,))
            admin.execute("delete from public.tickets where id=%s", (ticket,))
        admin.execute("update shoppilot_guardrail.queue_policy set global_limit=256,customer_limit=32")


def test_queue_capacity_rollback_leaves_clarification_retryable(queue_db, customer_client):
    admin, worker_dsn = queue_db
    tickets = []
    order, = admin.execute(
        "insert into public.orders(customer_id,status) values(%s,'shipped') returning id",
        (TEST_USERS["customer"],),
    ).fetchone()

    def create(subject):
        response = customer_client.post("/tickets", json={"subject": subject})
        assert response.status_code == 201
        ticket = response.json()["id"]
        tickets.append(ticket)
        return ticket

    def complete(worker, route):
        claim, = worker.execute("select shoppilot_ticket.claim(%s)", (uuid4(),)).fetchone()
        params = claim["id"], claim["token"]
        assert worker.execute("select shoppilot_ticket.start(%s,%s)", params).fetchone() == (True,)
        return worker.execute(
            "select shoppilot_ticket.complete(%s,%s,%s)", (*params, Jsonb({"route": route})),
        ).fetchone()[0]

    try:
        admin.execute("update shoppilot_guardrail.queue_policy set global_limit=1,customer_limit=1")
        original = create("What is the status of my order?")
        with psycopg.connect(worker_dsn, autocommit=True) as worker:
            prompt = complete(worker, "order")
            assert prompt["status"] == "waiting_customer"
            create("Need additional help")
            body = {
                "client_message_id": str(uuid4()), "in_reply_to_message_id": prompt["message_id"],
                "order_id": str(order), "content": "This is the order.",
            }
            path = f"/tickets/{original}/messages"
            assert customer_client.post(path, json=body).status_code == 503
            assert admin.execute(
                "select status::text,order_id from public.tickets where id=%s", (original,),
            ).fetchone() == ("waiting_customer", None)
            assert admin.execute(
                "select count(*) from public.ticket_messages where ticket_id=%s", (original,),
            ).fetchone() == (1,)
            assert complete(worker, "unsupported")["status"] == "escalated"
            response = customer_client.post(path, json=body)
            assert response.status_code == 201
            assert customer_client.post(path, json=body).json()["id"] == response.json()["id"]
            assert admin.execute(
                "select generation,status from shoppilot_ticket.jobs where ticket_id=%s order by generation", (original,),
            ).fetchall() == [(1, "succeeded"), (2, "queued")]
    finally:
        for ticket in tickets:
            admin.execute("delete from public.escalations where ticket_id=%s", (ticket,))
            admin.execute(
                "delete from public.ticket_messages where ticket_id=%s and in_reply_to_message_id is not null", (ticket,),
            )
            admin.execute("delete from public.ticket_messages where ticket_id=%s", (ticket,))
            admin.execute("delete from shoppilot_ticket.jobs where ticket_id=%s and generation=2", (ticket,))
            admin.execute("delete from shoppilot_ticket.jobs where ticket_id=%s", (ticket,))
            admin.execute("delete from public.audit_logs where metadata->>'ticket_id'=%s", (ticket,))
            admin.execute("delete from public.tickets where id=%s", (ticket,))
        admin.execute("delete from public.orders where id=%s", (order,))
        admin.execute("update shoppilot_guardrail.queue_policy set global_limit=256,customer_limit=32")


def test_shared_provider_budget_across_api_and_worker_with_settlement(queue_db):
    admin, worker_dsn = queue_db
    admin.execute(
        "insert into shoppilot_guardrail.provider_budget(quota_group,model,rpm,tpm,rpd,max_active) "
        "values('generation','synthetic',4,4000,2,1)"
    )
    running = Event()
    release = Event()
    calls = []
    api = SharedProviderBudget(API_DATABASE_URL, "generation", "synthetic")
    worker = SharedProviderBudget(worker_dsn, "generation", "synthetic")

    def blocked_transport():
        calls.append("api")
        running.set()
        assert release.wait(5)

    def invoke(budget, call):
        budget.call(call, input_bytes=32, deadline_at=None, cancel_event=None)

    try:
        api.ensure_ready()
        worker.ensure_ready()
        with ThreadPoolExecutor(max_workers=1) as executor:
            active = executor.submit(invoke, api, blocked_transport)
            try:
                assert running.wait(5)
                with pytest.raises(ProviderCallError) as denied:
                    invoke(worker, lambda: calls.append("not admitted"))
                assert denied.value.kind == KIND_RATE_LIMITED
            finally:
                release.set()
            active.result(timeout=5)
        invoke(worker, lambda: calls.append("worker"))
        with pytest.raises(ProviderCallError):
            invoke(api, lambda: calls.append("not admitted"))
        assert calls == ["api", "worker"]
        assert admin.execute(
            "select requests_day,tokens_minute from shoppilot_guardrail.provider_budget where quota_group='generation'"
        ).fetchone() == (2, 1088)
        assert not admin.execute("select exists(select from shoppilot_guardrail.provider_permits)").fetchone()[0]
    finally:
        admin.execute("delete from shoppilot_guardrail.provider_permits")
        admin.execute("delete from shoppilot_guardrail.provider_budget where quota_group='generation'")


def test_private_admission_privileges_are_exact(queue_db):
    admin, _ = queue_db
    assert admin.execute(
        "select count(*),count(*) filter (where relrowsecurity) from pg_class "
        "where relnamespace='shoppilot_guardrail'::regnamespace and relkind='r'"
    ).fetchone() == (7, 7)
    for role in ("anon", "authenticated", "service_role", "shoppilot_api", "shoppilot_ticket_worker"):
        grant = admin.execute(
            "select exists(select from pg_class where relnamespace='shoppilot_guardrail'::regnamespace "
            "and relkind='r' and has_table_privilege(%s,oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE'))",
            (role,),
        ).fetchone()[0]
        assert not grant
        assert admin.execute(
            "select has_function_privilege(%s,'shoppilot_guardrail.acquire_provider(text,text,integer)','EXECUTE'),"
            "has_function_privilege(%s,'shoppilot_guardrail.acquire_request(text,uuid,uuid)','EXECUTE')",
            (role, role),
        ).fetchone() == (role in {"shoppilot_api", "shoppilot_ticket_worker"}, role == "shoppilot_api")


def test_expired_lease_and_stale_release_do_not_affect_current_owner(queue_db):
    admin, _ = queue_db
    customer = TEST_USERS["customer"]
    admin.execute("update shoppilot_guardrail.concurrency_policy set actor_limit=1 where kind='interactive'")
    try:
        with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
            def acquire():
                return api.execute(
                    "select shoppilot_guardrail.acquire_request('interactive',%s,null)", (customer,),
                ).fetchone()[0]

            old = acquire()
            assert old and acquire() is None
            admin.execute(
                "update shoppilot_guardrail.request_leases set expires_at=clock_timestamp() where token=%s", (old,),
            )
            current = acquire()
            assert current and current != old
            api.execute("select shoppilot_guardrail.release_request(%s)", (old,))
            assert acquire() is None
            api.execute("select shoppilot_guardrail.release_request(%s)", (current,))
            assert acquire()
    finally:
        admin.execute("update shoppilot_guardrail.concurrency_policy set actor_limit=4 where kind='interactive'")


def test_generation_budget_counts_retries_and_starts_shared_cooldown(queue_db):
    admin, worker_dsn = queue_db
    admin.execute(
        "insert into shoppilot_guardrail.provider_budget(quota_group,model,rpm,tpm,max_active) "
        "values('generation','synthetic',10,100000,2)"
    )
    calls = 0

    def create(**_kwargs):
        nonlocal calls
        calls += 1
        if calls in {1, 3}:
            error = RuntimeError("Synthetic Gemini SDK error")
            error.status_code = 503 if calls == 1 else 429
            error.response = SimpleNamespace(headers={"Retry-After": "20"} if calls == 3 else {})
            raise error
        return SimpleNamespace(status="completed", output_text="synthetic")

    def provider(dsn):
        return GeminiGenerationProvider(
            SimpleNamespace(interactions=SimpleNamespace(create=create)), model="synthetic",
            retry_policy=RetryPolicy(max_attempts=2),
            shared_budget=SharedProviderBudget(dsn, "generation", "synthetic"),
        )

    try:
        api = provider(API_DATABASE_URL)
        assert api.generate(_prompt()) == "synthetic"
        with pytest.raises(GenerationError) as limited:
            api.generate(_prompt())
        assert limited.value.stage == "rate_limited"
        with pytest.raises(GenerationError) as worker_limited:
            provider(worker_dsn).generate(_prompt())
        assert worker_limited.value.stage == "rate_limited"
        assert calls == 3
        assert admin.execute(
            "select requests_day,cooldown_until>clock_timestamp() from shoppilot_guardrail.provider_budget "
            "where quota_group='generation'"
        ).fetchone() == (3, True)
    finally:
        admin.execute("delete from shoppilot_guardrail.provider_permits")
        admin.execute("delete from shoppilot_guardrail.provider_budget where quota_group='generation'")


def test_provider_admission_fails_closed_on_deadline_or_database_error(monkeypatch):
    budget = SharedProviderBudget(API_DATABASE_URL, "generation", "synthetic")
    lookups = []

    def unavailable(*args):
        lookups.append(args)
        raise psycopg.OperationalError("Synthetic database outage")

    def transport():
        pytest.fail("Provider dispatched without durable admission")

    monkeypatch.setattr(budget, "_sql", unavailable)
    with pytest.raises(ProviderCallError) as late:
        budget.call(transport, input_bytes=20, deadline_at=time.monotonic() + 1, cancel_event=None)
    assert late.value.kind == KIND_TIMEOUT and not lookups
    with pytest.raises(ProviderCallError) as outage:
        budget.call(transport, input_bytes=20, deadline_at=None, cancel_event=None)
    assert outage.value.kind == KIND_TRANSIENT and len(lookups) == 1
