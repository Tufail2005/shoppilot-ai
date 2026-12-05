import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
import pytest

from app.repositories import admin_analytics
from app.schemas.admin_analytics import AdminAnalyticsOut, AnalyticsQuery, OUTCOMES, TOOL_NAMES
from app.services.admin_analytics import MAX_RESPONSE_BYTES, read_analytics
from tests.conftest import ADMIN_DATABASE_URL, API_DATABASE_URL
from tests.security_support import create_user, delete_user
from tests.test_admin_overview import ACTOR, CUSTOMER, bearer_accounts, db  # noqa: F401
from tests.test_admin_overview import test_function_acl_and_rls as phase16_acl
from tests.test_phase_12_queue import queue_db  # noqa: F401
from tests.test_phase_13_escalation_review import Fixtures
from tests.test_phase_13_human_decisions import _decision, _payload

ROUTE = "/admin/analytics"
FUNCTION = "shoppilot_ticket.admin_analytics(uuid,integer,date,date)"
ADMIT = "shoppilot_guardrail.admit_analytics(uuid)"


def read(conn, query=None, actor=ACTOR):
    days = int((query or AnalyticsQuery()).range[:-1])
    raw = conn.execute("select shoppilot_ticket.admin_analytics(%s,%s,null,null)::text", (actor, days)).fetchone()[0]
    return AdminAnalyticsOut.model_validate_json(raw)


def clear_cooldown(db):
    db.execute("delete from shoppilot_guardrail.request_windows where operation='admin_analytics'")


@contextmanager
def _busy_backends(count=3, seconds=3):
    """Hold `count` other client backends in this database actively running."""
    ready = [Event() for _ in range(count)]

    def hold(marker):
        with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
            marker.set()
            conn.execute("select pg_sleep(%s)", (seconds,))

    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(hold, marker) for marker in ready]
        for marker in ready:
            assert marker.wait(5)
        try:
            yield
        finally:
            for future in futures:
                future.result()


def _wait_active(db, minimum):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if db.execute(
            "select count(*) from pg_stat_activity where datname=current_database() "
            "and pid<>pg_backend_pid() and backend_type='client backend' and state='active'"
        ).fetchone()[0] >= minimum:
            return
        sleep(0.02)
    raise AssertionError("background backends did not become active")


@pytest.fixture
def historical(db):
    today = db.execute("select (statement_timestamp() at time zone 'UTC')::date").fetchone()[0]
    start = datetime.combine(today - timedelta(days=7), time.min, tzinfo=timezone.utc)
    with db.transaction(force_rollback=True):
        yield db, start, AnalyticsQuery(range="7d")


def test_acl_and_rls(queue_db):
    phase16_acl(queue_db)
    conn, worker_dsn = queue_db
    assert conn.execute(
        """
        select prosecdef, provolatile, proconfig, pg_get_userbyid(proowner)
        from pg_proc where oid=%s::regprocedure
        """, (FUNCTION,),
    ).fetchone() == (
        True, "s", ['search_path=""', 'TimeZone=UTC', 'work_mem=32MB',
                    'plan_cache_mode=force_custom_plan', 'enable_nestloop=off'], "postgres",
    )
    for routine in (FUNCTION, ADMIT):
        assert conn.execute(
            "select array_agg(rolname order by rolname) from pg_roles "
            "where not rolsuper and rolname <> 'postgres' and has_function_privilege(oid,%s,'EXECUTE')",
            (routine,),
        ).fetchone() == (["shoppilot_api"],)
    # The rejected projection schema and its tables/routines are fully removed.
    assert conn.execute(
        "select count(*) from pg_namespace where nspname='shoppilot_analytics'"
    ).fetchone() == (0,)
    assert conn.execute(
        """
        select count(*), count(*) filter (where relrowsecurity) from pg_class
        where relkind in ('r', 'p') and relnamespace in (
            'public'::regnamespace, 'shoppilot_ticket'::regnamespace,
            'shoppilot_guardrail'::regnamespace, 'shoppilot_checkpoint'::regnamespace
        )
        """,
    ).fetchone() == (34, 34)
    with psycopg.connect(worker_dsn) as worker, pytest.raises(psycopg.errors.InsufficientPrivilege):
        read(worker)
    with psycopg.connect(worker_dsn) as worker, pytest.raises(psycopg.errors.InsufficientPrivilege):
        worker.execute("select shoppilot_guardrail.admit_analytics(%s)", (ACTOR,))


def test_range_and_lock(db):
    with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
        api.execute("set time zone 'Pacific/Auckland'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            read(api, actor=CUSTOMER)
        with db.transaction():
            db.execute("select pg_advisory_xact_lock(1717, 1)")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                read(api)
        for preset, days in (("1d", 1), ("7d", 7), ("30d", 30)):
            result = read(api, AnalyticsQuery(range=preset))
            assert result.range.selection == preset
            assert len(result.daily) == days
            assert not result.range.partial_last_day and all(not row.partial for row in result.daily)
            assert result.range.end_at.time() == time.min
            assert result.range.end_at.date() == result.range.as_of.date()
            assert result.range.start_at.utcoffset() == timedelta(0)
        today = result.range.as_of.date()
        for args in ((90, None, None), (None, today - timedelta(days=1), today), (1, today, None)):
            with pytest.raises(psycopg.errors.InvalidParameterValue):
                api.execute("select shoppilot_ticket.admin_analytics(%s,%s,%s,%s)", (ACTOR, *args))


def test_exact_utc_midnight_reports_yesterday_only(db):
    with db.transaction(force_rollback=True):
        definition = db.execute("select pg_get_functiondef(%s::regprocedure)", (FUNCTION,)).fetchone()[0]
        assert definition.count("pg_catalog.statement_timestamp()") == 1
        db.execute(definition.replace(
            "pg_catalog.statement_timestamp()", "timestamptz '2026-12-03 00:00:00+00'",
        ))
        result = read(db, AnalyticsQuery(range="1d"))
        assert result.range.as_of == result.range.end_at
        assert result.range.end_at.hour == 0
        assert result.range.partial_last_day is False
        assert [str(bucket.date) for bucket in result.daily] == ["2026-12-02"]


def test_aggregate_slot_released_on_connection_failure(db):
    api = psycopg.connect(API_DATABASE_URL)
    try:
        read(api)
        assert db.execute("select pg_terminate_backend(%s)", (api.info.backend_pid,)).fetchone() == (True,)
        with pytest.raises(psycopg.OperationalError):
            api.execute("select 1")
        assert read(db).range.selection == "30d"
    finally:
        api.close()


def test_cancelled_read_releases_aggregate_slot(db, client, monkeypatch):
    from app.main import app

    taken, released = Event(), Event()
    original = admin_analytics.snapshot

    async def wait_after_slot(cursor, subject, query):
        await original(cursor, subject, query)
        taken.set()
        await asyncio.Event().wait()

    async def read_then_cancel():
        try:
            await read_analytics(app.state.db, UUID(ACTOR), AnalyticsQuery())
        finally:
            released.set()

    clear_cooldown(db)
    monkeypatch.setattr(admin_analytics, "snapshot", wait_after_slot)
    assert client.portal is not None
    pending = client.portal.start_task_soon(read_then_cancel)
    try:
        assert taken.wait(3), "Analytics did not acquire the fixture slot"
        with pytest.raises(psycopg.errors.LockNotAvailable):
            read(db)
    finally:
        pending.cancel()
        assert released.wait(3), "Cancellation did not unwind the database transaction"
    # Admission was committed before the aggregate, so the cancelled accepted
    # execution still consumes the shared cooldown.
    retry, = db.execute("select shoppilot_guardrail.admit_analytics(%s)", (ACTOR,)).fetchone()
    assert 1 <= retry <= 30
    clear_cooldown(db)
    assert read(db).range.selection == "30d"


def test_cooldown_is_shared_across_admins_processes_and_not_extended(db):
    second = create_user(role="admin")
    sentinel = UUID(int=0)
    clear_cooldown(db)
    try:
        assert second.id != ACTOR
        with psycopg.connect(API_DATABASE_URL, autocommit=True) as first, \
                psycopg.connect(API_DATABASE_URL, autocommit=True) as other:
            assert first.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (ACTOR,)
            ).fetchone() == (0,)
            retry, = other.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (second.id,)
            ).fetchone()
            # A second administrator and a second process share one window.
            assert 1 <= retry <= 30
            sleep(1.05)
            later, = other.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (second.id,)
            ).fetchone()
            # Rejected requests do not extend the cooldown.
            assert 1 <= later < retry
        clear_cooldown(db)
        # The remaining seconds come from the stored expiry, not a fixed
        # calendar window.
        db.execute(
            "insert into shoppilot_guardrail.request_windows(operation,actor,expires_at,used) "
            "values ('admin_analytics',%s,clock_timestamp()+interval '5 seconds',1)", (sentinel,),
        )
        with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
            retry, = api.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (second.id,)
            ).fetchone()
            assert 1 <= retry <= 5
            # The sentinel identifies the shared window, never an authorized user.
            assert api.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (UUID(int=0),)
            ).fetchone() == (-1,)
    finally:
        clear_cooldown(db)
        delete_user(second)


def test_analytics_sentinel_is_not_a_real_profile(db):
    zero = UUID(int=0)
    assert db.execute("select count(*) from public.profiles where id=%s", (zero,)).fetchone() == (0,)
    with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
        assert api.execute(
            "select shoppilot_guardrail.admit_analytics(%s)", (zero,)
        ).fetchone() == (-1,)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            read(api, actor=zero)


def test_admission_cooldown_and_actor_check(db):
    clear_cooldown(db)
    try:
        with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
            assert api.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (ACTOR,)
            ).fetchone() == (0,)
            retry, = api.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (ACTOR,)
            ).fetchone()
            assert 1 <= retry <= 30
            assert api.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (CUSTOMER,)
            ).fetchone() == (-1,)
            assert api.execute(
                "select shoppilot_guardrail.admit_analytics(%s)", (uuid4(),)
            ).fetchone() == (-1,)
    finally:
        clear_cooldown(db)


def test_busy_database_defers_analytics_without_consuming_cooldown(
    db, client, bearer_accounts, monkeypatch
):
    (_, admin), _ = bearer_accounts
    clear_cooldown(db)
    with monkeypatch.context() as patch:
        def fail(*_):
            raise AssertionError("aggregate ran while the database was busy")

        patch.setattr(admin_analytics, "snapshot", fail)
        with _busy_backends():
            _wait_active(db, 3)
            response = client.get(ROUTE, headers=admin)
            assert response.status_code == 503, response.text
            assert response.headers["Retry-After"] == "2"
            assert response.headers["cache-control"] == "private, no-store"
            # A second administrator on another API process sees the same
            # database-wide signal, and the busy rejection started no cooldown.
            second = create_user(role="admin")
            try:
                with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
                    assert api.execute(
                        "select shoppilot_guardrail.admit_analytics(%s)", (second.id,)
                    ).fetchone() == (-2,)
            finally:
                delete_user(second)
            assert db.execute(
                "select count(*) from shoppilot_guardrail.request_windows "
                "where operation='admin_analytics'"
            ).fetchone() == (0,)
    # The same administrator's explicit retry is admitted once the load drops.
    assert client.get(ROUTE, headers=admin).status_code == 200
    clear_cooldown(db)


def test_running_aggregate_survives_rising_load(db, client, bearer_accounts, monkeypatch):
    (_, admin), _ = bearer_accounts
    clear_cooldown(db)
    original, entered, release = admin_analytics.snapshot, Event(), Event()

    async def slow(cursor, actor, query):
        entered.set()
        assert await asyncio.to_thread(release.wait, 10)
        return await original(cursor, actor, query)

    monkeypatch.setattr(admin_analytics, "snapshot", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.get, ROUTE, headers=admin)
        assert entered.wait(10)
        # The admitted aggregate keeps its own snapshot and deadline; new
        # reports are deferred instead of queueing behind it.
        with _busy_backends():
            _wait_active(db, 3)
            with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
                assert api.execute(
                    "select shoppilot_guardrail.admit_analytics(%s)", (ACTOR,)
                ).fetchone() == (-2,)
            release.set()
        assert pending.result(timeout=20).status_code == 200
    clear_cooldown(db)


def test_http_auth_validation_and_concurrent_revocation(db, client, bearer_accounts, monkeypatch):
    (actor, admin), (_, customer) = bearer_accounts
    for headers, expected in [({}, 401), (customer, 403)]:
        response = client.get(ROUTE, headers=headers)
        assert response.status_code == expected, response.text
        assert response.headers["cache-control"] == "private, no-store"
    clear_cooldown(db)
    response = client.get(ROUTE, headers=admin)
    assert response.status_code == 200, response.text
    assert response.json()["range"]["selection"] == "30d"
    assert response.headers["cache-control"] == "private, no-store"
    for query in ("range=90d", "range=custom", "range=7d&range=30d", "actor=x", "start=2000-01-01",
                  "start=2000-1-01&end=2000-01-02", "range=7d&start=2000-01-01&end=2000-01-02",
                  "start=2000-01-01&end=2000-04-01", "range=%27%20OR%201%3D1", "start=2000-01-02&end=2000-01-01"):
        response = client.get(f"{ROUTE}?{query}", headers=admin)
        assert response.status_code == 422, response.text
        assert response.json() == {"detail": "Invalid analytics range"}
        assert response.headers["cache-control"] == "private, no-store"

    original = admin_analytics.snapshot
    for revoke, restore in (
        ("update public.profiles set role='customer' where id=%s",
         "update public.profiles set role='admin' where id=%s"),
        ("update auth.users set banned_until=now() + interval '1 day' where id=%s",
         "update auth.users set banned_until=null where id=%s"),
    ):
        async def revoke_in_flight(cursor, subject, query):
            result = await original(cursor, subject, query)
            db.execute(revoke, (actor,))
            return result

        clear_cooldown(db)
        with monkeypatch.context() as patch:
            patch.setattr(admin_analytics, "snapshot", revoke_in_flight)
            result = client.get(ROUTE, headers=admin)
        try:
            assert result.status_code == 403, result.text
            assert result.json() == {"detail": "Insufficient permissions"}
            assert client.get(ROUTE, headers=admin).status_code == 403
        finally:
            db.execute(restore, (actor,))

    async def timeout_after_lock(cursor, subject, query):
        await original(cursor, subject, query)
        await cursor.execute("select pg_sleep(11)")

    clear_cooldown(db)
    with monkeypatch.context() as patch:
        patch.setattr(admin_analytics, "snapshot", timeout_after_lock)
        response = client.get(ROUTE, headers=admin)
        assert response.status_code == 504, response.text
    clear_cooldown(db)
    assert client.get(ROUTE, headers=admin).status_code == 200


def test_http_cooldown_returns_retry_after_without_running_aggregate(
    db, client, bearer_accounts, monkeypatch
):
    (_, admin), _ = bearer_accounts
    clear_cooldown(db)
    assert client.get(ROUTE, headers=admin).status_code == 200

    def fail(*_):
        raise AssertionError("aggregate ran during an active cooldown")

    monkeypatch.setattr(admin_analytics, "snapshot", fail)
    for query in ("", "?range=7d"):
        response = client.get(f"{ROUTE}{query}", headers=admin)
        assert response.status_code == 429, response.text
        assert 1 <= int(response.headers["Retry-After"]) <= 30
        assert response.headers["cache-control"] == "private, no-store"
    clear_cooldown(db)


def test_failed_aggregate_still_consumes_cooldown(db, client, bearer_accounts, monkeypatch):
    (_, admin), _ = bearer_accounts
    clear_cooldown(db)

    async def boom(*_):
        raise ValueError("aggregate failed after admission")

    with monkeypatch.context() as patch:
        patch.setattr(admin_analytics, "snapshot", boom)
        assert client.get(ROUTE, headers=admin).status_code == 500
    response = client.get(ROUTE, headers=admin)
    assert response.status_code == 429
    clear_cooldown(db)


def ticket(conn, created):
    return conn.execute(
        "insert into public.tickets(customer_id,subject,created_at,ai_scheduling_required) "
        "values (%s,'private-analytics-ticket',%s,false) returning id", (CUSTOMER, created),
    ).fetchone()[0]


def audit(conn, action, actor, at, metadata, resource="public.tickets"):
    conn.execute(
        "insert into public.audit_logs(actor_id,actor_type,action,resource,created_at,metadata) "
        "values (%s,%s,%s,%s,%s,%s::jsonb)",
        (ACTOR if actor == "admin" else CUSTOMER if actor == "customer" else None,
         actor, action, resource, at, json.dumps({key: str(value) if key.endswith("_id") else value
                                               for key, value in metadata.items()})),
    )


def status(conn, target, at, old, new):
    audit(conn, "ticket.updated", "admin", at,
          {"ticket_id": target, "changed_fields": ["status"], "previous_status": old, "new_status": new})


def published(conn, target, at, outcome="resolved", generation=1):
    job = conn.execute(
        """
        insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,created_at,
            started_at,completed_at,attempt_count,outcome,outcome_digest)
        values (%s,%s,%s,'succeeded',%s,%s,%s,1,%s,sha256('fixture'::bytea)) returning id
        """, (target, generation, "created" if generation == 1 else "historical", at, at, at, outcome),
    ).fetchone()[0]
    message = conn.execute(
        "insert into public.ticket_messages(ticket_id,sender_type,content,ai_job_id,created_at) "
        "values (%s,'ai','private-analytics-result',%s,%s) returning id", (target, job, at),
    ).fetchone()[0]
    metadata = {"ticket_id": target, "job_id": job, "message_id": message,
                "previous_status": "in_progress", "new_status": outcome}
    audit(conn, "ticket.ai_outcome", "ai", at, metadata)
    return job, metadata


def seed_resolution_example(conn, boundary):
    hour = timedelta(hours=1)
    chart_day = boundary + timedelta(days=1)
    resolved_at = chart_day + 2 * hour
    autonomous = ticket(conn, resolved_at - hour)
    job, metadata = published(conn, autonomous, resolved_at)
    audit(conn, "ticket.ai_outcome", "ai", resolved_at + hour, metadata)
    audit(conn, "ticket.created", "customer", resolved_at - hour,
          {"ticket_id": autonomous, "job_id": job, "status": "open", "job_status": "queued", "assigned_to_type": "ai"})
    takeover = ticket(conn, resolved_at - 2 * hour)
    published(conn, takeover, resolved_at)
    conn.execute(
        """
        insert into shoppilot_ticket.ticket_operations(ticket_id,operation,actor_id,actor_role,
            client_request_id,request_digest,expected_state,result,created_at)
        values (%s,'takeover',%s,'admin',%s,sha256('fixture'::bytea),repeat('a',64),'{}',%s)
        """, (takeover, ACTOR, uuid4(), resolved_at - hour),
    )
    human = ticket(conn, boundary - hour)
    review_job, _ = published(conn, human, boundary + hour, "escalated")
    proposal = conn.execute(
        """
        insert into public.escalations(ticket_id,ticket_job_id,type,proposed_action,created_at,status,resolved_at,resolved_by)
        values (%s,%s,'verify_facts','{}',%s,'rejected',%s,%s) returning id
        """, (human, review_job, boundary + hour, boundary + 2 * hour, ACTOR),
    ).fetchone()[0]
    public_decision = conn.execute(
        """
        insert into public.ticket_messages(ticket_id,sender_type,sender_id,is_internal,content,created_at)
        values (%s,'admin',%s,false,'Private fixture text excluded from analytics',%s) returning id
        """, (human, ACTOR, boundary + 2 * hour),
    ).fetchone()[0]
    conn.execute(
        """
        insert into shoppilot_ticket.escalation_decisions(id,escalation_id,ticket_id,job_id,escalation_type,
            action,outcome,actor_id,actor_role,client_request_id,expected_fingerprint,applied_fingerprint,
            request_digest,outcome_digest,decision_reason,message_id,decided_at)
        select r.id,r.escalation_id,r.ticket_id,r.job_id,r.escalation_type,r.action,r.outcome,r.actor_id,
            r.actor_role,r.client_request_id,r.expected_fingerprint,r.applied_fingerprint,r.request_digest,
            shoppilot_ticket.review_outcome_digest(r),r.decision_reason,r.message_id,r.decided_at
        from jsonb_populate_record(null::shoppilot_ticket.escalation_decisions, jsonb_build_object(
            'id',gen_random_uuid(),'escalation_id',%s::uuid,'ticket_id',%s::uuid,'job_id',%s::uuid,
            'escalation_type','verify_facts','action','reject','outcome','rejected','actor_id',%s::uuid,
            'actor_role','admin','client_request_id',%s::uuid,'expected_fingerprint',repeat('a',64),
            'applied_fingerprint',repeat('a',64),'request_digest',sha256('request'::bytea),
            'decision_reason','Independent fixture reason','message_id',%s::uuid,'decided_at',%s::timestamptz
        )) r
        """, (proposal, human, review_job, ACTOR, uuid4(), public_decision, boundary + 2 * hour),
    )
    published(conn, human, boundary + 3 * hour, generation=2)
    legacy = ticket(conn, resolved_at - 5 * hour)
    published(conn, legacy, resolved_at)
    repeat = ticket(conn, boundary - 2 * hour)
    status(conn, repeat, boundary - timedelta(days=60), "in_progress", "resolved")
    status(conn, repeat, boundary, "resolved", "open")
    status(conn, repeat, boundary + hour, "in_progress", "resolved")
    status(conn, repeat, boundary + 2 * hour, "resolved", "closed")
    status(conn, repeat, boundary + timedelta(days=7), "in_progress", "resolved")
    ticket(conn, boundary + timedelta(days=7))
    audit(conn, "ticket.updated", "admin", boundary,
          {"ticket_id": "malformed", "changed_fields": ["status"], "previous_status": "in_progress", "new_status": "resolved"})
    audit(conn, "ticket.updated", "admin", boundary,
          {"ticket_id": legacy, "changed_fields": ["priority"], "previous_status": "in_progress", "new_status": "resolved"})
    return autonomous


def test_resolution_history(historical):
    conn, boundary, query = historical
    autonomous = seed_resolution_example(conn, boundary)
    result = read(conn, query)
    assert result.tickets.first_recorded_resolved == 4
    assert result.tickets.resolution_events == 5
    assert (result.tickets.reopen_events, result.tickets.close_events) == (1, 1)
    assert (result.attribution.ai_only, result.attribution.human_involved, result.attribution.unknown) == (1, 2, 1)
    assert result.attribution.known_share == 0.75
    assert result.tickets.resolution_time.n == 4
    assert result.tickets.resolution_time.median_seconds == 10_800
    assert result.tickets.resolution_time.p90_seconds == 16_920
    assert result.human.takeovers == 1
    assert result.escalations.rejected == 1
    assert result.human.public_replies == 0
    assert result.provider.status == result.coverage.security.status == "unavailable"
    assert "private-analytics" not in result.model_dump_json()
    assert str(autonomous) not in result.model_dump_json()
    assert result.daily[0].first_recorded_resolved == 1


def test_duration_exclusions_and_ambiguous_attribution(historical):
    conn, at, query = historical
    hour = timedelta(hours=1)
    bad = ticket(conn, at + 2 * hour)
    status(conn, bad, at + hour, "in_progress", "resolved")
    reopened = ticket(conn, at)
    status(conn, reopened, at + hour, "resolved", "open")
    published(conn, reopened, at + 2 * hour)
    ambiguous = ticket(conn, at)
    job, _ = published(conn, ambiguous, at + 2 * hour)
    audit(conn, "ticket.created", "customer", at,
          {"ticket_id": ambiguous, "job_id": job, "status": "open", "job_status": "queued", "assigned_to_type": "ai"})
    status(conn, ambiguous, at + 2 * hour, "in_progress", "resolved")
    result = read(conn, query)
    assert result.attribution.unknown == 2
    assert result.attribution.human_involved == 1
    assert result.tickets.resolution_time.invalid_duration == 1
    assert result.tickets.resolution_time.earlier_resolution_unobserved == 1
    assert result.tickets.resolution_time.n == 1


def seed_review_example(db):
    fixtures = Fixtures(db)
    first, second = fixtures.ticket(), fixtures.ticket()
    rejected = fixtures.escalation(first, fixtures.job(first))
    superseded = fixtures.escalation(second, fixtures.job(second))
    fixtures.escalation(second, fixtures.job(second, generation=2))
    payload = _payload(db, rejected, reason="An independently confirmed review")
    first_decision = _decision(db, rejected, "reject", payload)
    assert first_decision["outcome"] == "rejected" and not first_decision["replayed"]
    assert _decision(db, rejected, "reject", payload)["replayed"]
    assert db.execute(
        "select shoppilot_ticket.supersede_stale_escalation(%s)", (superseded,),
    ).fetchone()[0] == {"status": "superseded"}


def test_real_decision_replay_and_supersession(db):
    with db.transaction(force_rollback=True):
        seed_review_example(db)
        definition = db.execute("select pg_get_functiondef(%s::regprocedure)", (FUNCTION,)).fetchone()[0]
        db.execute(definition.replace("pg_catalog.statement_timestamp()",
                                      "(pg_catalog.statement_timestamp() + interval '1 day')"))
        result = read(db, AnalyticsQuery(range="1d"))
        assert (result.escalations.proposals, result.escalations.unique_tickets) == (3, 2)
        assert (result.escalations.rejected, result.escalations.superseded) == (1, 1)
        assert result.escalations.decision_time.n == 1
        assert result.human.public_replies == 0
        assert result.human.tickets_with_action == 1

def seed_feedback_tool_example(conn, at, customer=CUSTOMER):
    conversation = conn.execute(
        "insert into public.conversations(user_id,created_at) values (%s,%s) returning id", (customer, at),
    ).fetchone()[0]
    messages = []
    for index in range(5):
        user = conn.execute(
            "insert into public.messages(conversation_id,role,content,created_at,client_message_id)"
            " values (%s,'user','private',%s,%s) returning id", (conversation, at, uuid4()),
        ).fetchone()[0]
        messages.append(conn.execute(
            "insert into public.messages(conversation_id,role,content,created_at,reply_to_message_id,citations)"
            " values (%s,'assistant','private',%s,%s,%s::jsonb) returning id",
            (conversation, at, user, '[]' if index else '[{}]'),
        ).fetchone()[0])
    for message, rating in zip(messages, (1, 1, -1)):
        conn.execute("insert into public.feedback(message_id,rating) values (%s,%s)", (message, rating))
    for outcome, elapsed in zip(("ok", "empty", "incomplete", "denied", "timeout"), (10, 20, 30, 40, 50)):
        conn.execute(
            "insert into public.tool_runs(conversation_id,tool_name,result,created_at,completed_at,status,latency_ms)"
            " values (%s,'search_products',jsonb_build_object('outcome',%s::text),%s,%s,%s,%s)",
            (conversation, outcome, at, at, "success" if elapsed <= 30 else "failed", elapsed),
        )
    return messages[0]


def test_feedback_and_recorded_tools(historical):
    conn, at, query = historical
    replace_rating = seed_feedback_tool_example(conn, at)
    first = read(conn, query)
    assert first.chat.completed_turns == 5
    assert first.chat.average_completed_turns == 5
    assert first.chat.citation_share == 0.2
    assert first.chat.feedback.rated_share == 0.6
    assert first.chat.feedback.positive_share == 0.666667
    conn.execute("update public.feedback set rating=-1 where message_id=%s", (replace_rating,))
    changed = read(conn, query)
    assert changed.chat.feedback.rated_share == 0.6
    assert changed.chat.feedback.positive_share == 0.333333
    assert len(changed.tools.groups) == 1
    tool = changed.tools.groups[0]
    assert (tool.recorded, tool.success_share, tool.operational_issue_share) == (5, 0.6, 0.2)
    assert (tool.latency_n, tool.mean_ms, tool.median_ms, tool.p95_ms) == (5, 30, 30, 48)


def test_worker_recording_window_and_malformed_tool_rows(historical):
    conn, at, query = historical
    target = ticket(conn, at - timedelta(days=40))
    job, _ = published(conn, target, at - timedelta(days=40))
    conn.execute(
        """
        insert into public.tool_runs(ticket_job_id,job_attempt,job_ordinal,tool_name,result,status,
            created_at,completed_at,latency_ms)
        values (%s,1,1,'retrieve_public','{"outcome":"empty"}','success',%s,%s,8),
               (%s,1,2,'retrieve_public','{"outcome":"empty"}','success',%s,%s,9),
               (%s,1,3,'retrieve_public','{"outcome":"created"}','success',%s,%s,10)
        """, (job, at, at, job, at - timedelta(days=40), at - timedelta(days=40), job, at, at),
    )
    result = read(conn, query)
    assert result.tools.excluded_unclassifiable == 1
    assert len(result.tools.groups) == 1
    assert result.tools.groups[0].outcomes == {"empty": 1}
    assert result.tools.worker_window.start_at == result.range.start_at


def test_largest_serialized_response(db):
    result = read(db).model_dump(mode="json")
    large = 9_123_456_789_123
    for row in result["daily"]:
        for key in ("tickets_created", "first_recorded_resolved", "resolution_events", "reopen_events", "close_events",
                    "escalation_proposals", "unique_escalated_tickets", "approved", "rejected", "acknowledged",
                    "superseded", "takeovers", "public_replies", "returns_to_ai", "conversations_created"):
            row[key] = large
        row.update(completed_turns=large, conversations_with_completed_turns=large, average_completed_turns=1,
                   cited_replies=large, citation_share=1)
        row["resolution_time"].update(n=large, median_seconds=1234567890.123, p90_seconds=2345678901.234)
        row["feedback"].update(eligible=large * 2, rated=large * 2, positive=large, negative=large,
                               positive_share=0.5, rated_share=1)
    total = large * 30
    result["tickets"].update(created=total, first_recorded_resolved=total, resolution_events=total,
                             reopen_events=total, close_events=total)
    result["tickets"]["resolution_time"].update(n=total, median_seconds=1234567890.123, p90_seconds=2345678901.234)
    result["attribution"].update(total=total, ai_only=total, ai_only_share=1, human_involved_share=0,
                                 unknown_share=0, known_share=1)
    for key in ("proposals", "approved", "rejected", "acknowledged", "superseded"):
        result["escalations"][key] = total
    result["escalations"].update(unique_tickets=large, decision_time={
        "n": total * 3, "excluded": 0, "median_seconds": 1234567890.123, "p90_seconds": 2345678901.234})
    result["human"].update(takeovers=total, public_replies=total, returns_to_ai=total)
    result["chat"].update(conversations_created=total, completed_turns=total, conversations_with_completed_turns=total,
                          average_completed_turns=1, cited_replies=total, citation_share=1)
    result["chat"]["feedback"].update(eligible=total * 2, rated=total * 2, positive=total, negative=total,
                                      positive_share=0.5, rated_share=1)
    from app.schemas.admin_analytics import CONFIRM_SUCCESS, EXECUTION_ISSUES, LOOKUP_SUCCESS
    for scope, names in TOOL_NAMES.items():
        outcomes = OUTCOMES[scope]
        for name in names:
            result["tools"]["groups"].append({
                "scope": scope, "tool": name, "recorded": large * len(outcomes),
                "outcomes": dict.fromkeys(outcomes, large),
                "success_share": len(outcomes & (LOOKUP_SUCCESS | CONFIRM_SUCCESS)) / len(outcomes),
                "operational_issue_share": len(outcomes & EXECUTION_ISSUES) / len(outcomes),
                "latency_n": large, "mean_ms": 123.456, "median_ms": 123.456, "p95_ms": 234.567,
            })
    size = len(AdminAnalyticsOut.model_validate_json(json.dumps(result)).model_dump_json().encode())
    print(f"Fully populated analytics response: {size} bytes for 30 dates and 14 tool groups.")
    assert size <= MAX_RESPONSE_BYTES

def isolated_times(db):
    today = db.execute("select (statement_timestamp() at time zone 'UTC')::date").fetchone()[0]
    base = datetime.combine(today - timedelta(days=7), time.min, tzinfo=timezone.utc)
    return base, AnalyticsQuery(range="7d")


def test_worker_terminal_identities_and_lifecycle_events(db):
    base, query = isolated_times(db)
    with db.transaction(force_rollback=True):
        target = ticket(db, base)
        job, _ = published(db, target, base + timedelta(hours=1))
        for offset in (1, 2):
            at = base + timedelta(days=offset)
            for action, code in (("failed", "internal_error"), ("cancelled", "ticket_changed"),
                                 ("retried", "provider_transport"), ("expired", "lease_expired"),
                                 ("claimed", None)):
                metadata = {"ticket_id": target, "job_id": job}
                if code is not None:
                    metadata["code"] = code
                audit(db, f"ticket_job.{action}", "system", at, metadata, "shoppilot_ticket.jobs")
        worker = read(db, query).worker
        assert (worker.failed, worker.cancelled) == (1, 1)
        assert (worker.claim_events, worker.retry_scheduled_events, worker.lease_expiry_recovery_events) == (2, 2, 2)
        assert (worker.retained_jobs_created, worker.retained_jobs_first_claimed) == (1, 1)


def test_duplicate_publication_and_source_deletion(db):
    base, query = isolated_times(db)
    target = ticket(db, base + timedelta(hours=1))
    job, metadata = published(db, target, base + timedelta(hours=2))
    # A second audit for the same canonical job is not a second publication.
    audit(db, "ticket.ai_outcome", "ai", base + timedelta(hours=3), metadata)
    try:
        result = read(db, query)
        assert (result.tickets.first_recorded_resolved, result.tickets.resolution_events) == (1, 1)
        db.execute("delete from public.ticket_messages where ai_job_id=%s", (job,))
        result = read(db, query)
        assert (result.tickets.first_recorded_resolved, result.tickets.resolution_events) == (0, 0)
        db.execute("delete from public.audit_logs where metadata->>'ticket_id'=%s", (str(target),))
        assert read(db, query).tickets.first_recorded_resolved == 0
    finally:
        db.execute("delete from public.ticket_messages where ticket_id=%s", (target,))
        db.execute("delete from public.audit_logs where metadata->>'ticket_id'=%s", (str(target),))
        db.execute("delete from shoppilot_ticket.jobs where ticket_id=%s", (target,))
        db.execute("delete from public.tickets where id=%s", (target,))


def test_later_publication_does_not_change_the_first_resolution(db):
    base, query = isolated_times(db)
    target = ticket(db, base)
    published(db, target, base + timedelta(hours=1))
    try:
        assert read(db, query).tickets.first_recorded_resolved == 1
        published(db, target, base + timedelta(hours=2), generation=2)
        result = read(db, query)
        assert result.tickets.first_recorded_resolved == 1
    finally:
        db.execute("delete from public.ticket_messages where ticket_id=%s", (target,))
        db.execute("delete from public.audit_logs where metadata->>'ticket_id'=%s", (str(target),))
        db.execute("delete from shoppilot_ticket.jobs where ticket_id=%s", (target,))
        db.execute("delete from public.tickets where id=%s", (target,))


def test_prior_canonical_publication_and_human_action_outside_all_presets(historical):
    conn, boundary, query = historical
    earlier = boundary - timedelta(days=60)
    target = ticket(conn, earlier)
    _, metadata = published(conn, target, earlier)
    audit(conn, "ticket.ai_outcome", "ai", boundary, metadata)
    published(conn, target, boundary + timedelta(hours=1), generation=2)
    human = ticket(conn, earlier)
    published(conn, human, boundary + timedelta(hours=1))
    conn.execute(
        """
        insert into shoppilot_ticket.ticket_operations(ticket_id,operation,actor_id,actor_role,
            client_request_id,request_digest,expected_state,result,created_at)
        values (%s,'takeover',%s,'admin',%s,sha256('fixture'::bytea),repeat('a',64),'{}',%s)
        """, (human, ACTOR, uuid4(), earlier),
    )
    result = read(conn, query)
    assert (result.worker.succeeded, result.tickets.resolution_events, result.tickets.first_recorded_resolved) == (2, 2, 1)
    assert result.attribution.human_involved == 1
    assert result.human.takeovers == 0


def test_rewrite_preserves_the_complete_payload_at_a_fixed_clock(historical):
    conn, boundary, _ = historical
    seed_resolution_example(conn, boundary)
    seed_feedback_tool_example(conn, boundary)
    actor_clock = (boundary + timedelta(days=7, hours=12)).isoformat()
    call = "select shoppilot_ticket.admin_analytics(%s,%s,%s,%s)"
    installed = conn.execute("select pg_get_functiondef(%s::regprocedure)", (FUNCTION,)).fetchone()[0]
    migrations = Path(__file__).resolve().parents[3] / "supabase" / "migrations"
    source = (migrations / "20261203150000_phase_17_admin_analytics.sql").read_text(encoding="utf-8")
    original = source[source.index("create or replace function shoppilot_ticket.admin_analytics("):]
    original = original.split("alter function shoppilot_ticket.admin_analytics", 1)[0]
    start = (boundary + timedelta(days=6)).date()
    end = (boundary + timedelta(days=7)).date()
    definition = "pg_catalog.statement_timestamp()"
    # Freeze both bodies at the same instant, including the 720-hour tool cutoff.
    frozen = psycopg.sql.Literal(actor_clock).as_string(conn) + "::timestamptz"
    conn.execute(original.replace(definition, frozen))
    old = {days: conn.execute(call, args).fetchone()[0] for days, args in (
        (1, (ACTOR, None, start, end)),
        (7, (ACTOR, 7, None, None)),
        (30, (ACTOR, 30, None, None)),
    )}
    old[1]["range"]["selection"] = "1d"
    conn.execute(installed.replace(definition, frozen))
    for days, expected in old.items():
        assert conn.execute(call, (ACTOR, days, None, None)).fetchone()[0] == expected


def test_rollback_visibility(db):
    base, query = isolated_times(db)
    with db.transaction(force_rollback=True):
        target = ticket(db, base + timedelta(hours=1))
        published(db, target, base + timedelta(hours=2))
        assert read(db, query).tickets.first_recorded_resolved == 1
    assert read(db, query).tickets.first_recorded_resolved == 0


def test_source_truncate_is_reflected(db):
    base, query = isolated_times(db)
    target = ticket(db, base + timedelta(hours=1))
    published(db, target, base + timedelta(hours=2))
    try:
        with db.transaction(force_rollback=True):
            db.execute("truncate public.tickets cascade")
            result = read(db, query)
            assert (result.tickets.created, result.tickets.first_recorded_resolved) == (0, 0)
            assert result.worker.succeeded == 0
        assert read(db, query).tickets.first_recorded_resolved == 1
    finally:
        db.execute("delete from public.ticket_messages where ticket_id=%s", (target,))
        db.execute("delete from public.audit_logs where metadata->>'ticket_id'=%s", (str(target),))
        db.execute("delete from shoppilot_ticket.jobs where ticket_id=%s", (target,))
        db.execute("delete from public.tickets where id=%s", (target,))


def test_nonfinite_legacy_timestamps_do_not_abort(db):
    base, query = isolated_times(db)
    legacy = db.execute(
        "insert into public.tickets(customer_id,subject,created_at,ai_scheduling_required) "
        "values (%s,'nonfinite legacy','infinity',false) returning id", (CUSTOMER,),
    ).fetchone()[0]
    noisy = ticket(db, base + timedelta(hours=1))
    try:
        status(db, legacy, base + timedelta(hours=2), "in_progress", "resolved")
        db.execute(
            "insert into public.audit_logs(actor_type,action,resource,created_at,metadata) "
            "values ('admin','ticket.updated','public.tickets','infinity',%s::jsonb)",
            (json.dumps({"ticket_id": str(noisy), "changed_fields": ["status"],
                         "previous_status": "in_progress", "new_status": "resolved"}),),
        )
        result = read(db, query)
        assert result.tickets.first_recorded_resolved == 1
        assert result.tickets.resolution_time.invalid_duration == 1
        assert result.tickets.resolution_time.n == 0
    finally:
        db.execute("delete from public.audit_logs where metadata->>'ticket_id' in (%s,%s)",
                   (str(legacy), str(noisy)))
        db.execute("delete from public.tickets where id in (%s,%s)", (legacy, noisy))
