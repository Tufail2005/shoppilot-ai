import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from time import monotonic, sleep
from uuid import uuid4

import httpx
import jwt
import psycopg
import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege, NotNullViolation
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from app.repositories import admin_overview
from app.schemas.admin_overview import AdminOverviewOut
from tests.conftest import (
    ADMIN_DATABASE_URL,
    API_DATABASE_URL,
    LOCAL_SUPABASE_URL,
    TEST_USERS,
    _require_isolated_stack,
)
from tests.security_support import LOCAL_JWT_SECRET
from tests.test_phase_12_queue import queue_db  # noqa: F401


ACTOR = TEST_USERS["admin"]
CUSTOMER = TEST_USERS["customer"]
FUNCTION = "shoppilot_ticket.admin_overview(uuid)"


@pytest.fixture
def db():
    _require_isolated_stack()
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        yield conn


def snapshot(conn, actor=ACTOR):
    return conn.execute("select shoppilot_ticket.admin_overview(%s)", (actor,)).fetchone()[0]


def test_function_acl_and_rls(queue_db):
    db, worker_dsn = queue_db
    assert db.execute(
        "select prosecdef, provolatile, proconfig, pg_get_userbyid(proowner) "
        "from pg_proc where oid=%s::regprocedure", (FUNCTION,),
    ).fetchone() == (True, "s", ['search_path=""'], "postgres")
    assert db.execute(
        "select array_agg(rolname order by rolname) from pg_roles "
        "where not rolsuper and rolname <> 'postgres' and has_function_privilege(oid,%s,'EXECUTE')",
        (FUNCTION,),
    ).fetchone() == (["shoppilot_api"],)
    for schema, count in [("public", 19), ("shoppilot_ticket", 8),
                          ("shoppilot_guardrail", 7), ("shoppilot_checkpoint", 5)]:
        assert db.execute(
            "select count(*), count(*) filter (where relrowsecurity) from pg_class "
            "where relnamespace=%s::regnamespace and relkind in ('r','p')", (schema,),
        ).fetchone() == (count, count)
        if schema != "public":
            for role in ("anon", "authenticated", "service_role", "shoppilot_ticket_worker"):
                if role == "shoppilot_ticket_worker" and schema != "shoppilot_checkpoint":
                    continue  # worker has narrowly granted schema usage
                assert not db.execute(
                    "select has_schema_privilege(%s,%s,'USAGE')", (role, schema),
                ).fetchone()[0]
    for role in ("shoppilot_api", "shoppilot_ticket_worker"):
        assert db.execute(
            "select count(*) from pg_class where relkind='r' "
            "and relnamespace in ('shoppilot_ticket'::regnamespace, 'shoppilot_guardrail'::regnamespace) "
            "and has_any_column_privilege(%s,oid,'SELECT')", (role,),
        ).fetchone() == (0,)
    with psycopg.connect(worker_dsn) as worker, pytest.raises(InsufficientPrivilege):
        snapshot(worker)


@pytest.mark.parametrize("actor", [None, CUSTOMER, str(uuid4())])
def test_invalid_database_actor(db, actor):
    with psycopg.connect(API_DATABASE_URL) as api, pytest.raises(InsufficientPrivilege):
        snapshot(api, actor)


@pytest.fixture
def bearer_accounts(db):
    key = os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    created = []
    with httpx.Client(base_url=LOCAL_SUPABASE_URL, headers=headers, timeout=10) as auth:
        try:
            for role in ("admin", "customer"):
                email = f"overview-{uuid4()}@example.test"
                password = f"Aa1!{uuid4()}"
                response = auth.post("/auth/v1/admin/users", json={
                    "email": email, "password": password, "email_confirm": True,
                })
                assert response.status_code in (200, 201)
                actor = response.json()["id"]
                created.append(actor)
                db.execute("update public.profiles set role=%s where id=%s", (role, actor))
                response = auth.post("/auth/v1/token?grant_type=password", json={
                    "email": email, "password": password,
                })
                assert response.status_code == 200
                yield_account = (actor, {"Authorization": f"Bearer {response.json()['access_token']}"})
                if role == "admin":
                    admin = yield_account
                else:
                    customer = yield_account
            yield admin, customer
        finally:
            for actor in created:
                assert auth.delete(f"/auth/v1/admin/users/{actor}").status_code in (200, 204)


def test_authenticated_overview_and_failures(db, client, bearer_accounts, monkeypatch):
    (actor, admin), (_, customer) = bearer_accounts
    route = "/admin/overview"
    for headers, status in [({}, 401), (customer, 403), (admin, 200)]:
        result = client.get(route, headers=headers, params={"actor": ACTOR})
        assert result.status_code == status
        assert result.headers["cache-control"] == "private, no-store"
    assert result.json()["as_of"].endswith("Z")
    expired = jwt.encode(
        {"sub": actor, "role": "authenticated", "aud": "authenticated", "exp": 1},
        LOCAL_JWT_SECRET, algorithm="HS256",
    )
    assert client.get(route, headers={"Authorization": f"Bearer {expired}"}).status_code == 401
    read = admin_overview.snapshot

    async def demote(cursor, subject):
        assert str(subject) == actor
        db.execute("update public.profiles set role='customer' where id=%s", (actor,))
        return await read(cursor, subject)

    with monkeypatch.context() as patch:
        patch.setattr(admin_overview, "snapshot", demote)
        assert client.get(route, headers=admin, params={"actor": ACTOR}).status_code == 403
    assert client.get(route, headers=admin).status_code == 403
    db.execute("update public.profiles set role='admin' where id=%s", (actor,))
    for field in ("banned_until", "deleted_at"):
        statement = psycopg.sql.SQL("update auth.users set {} = {} where id=%s")
        update = statement.format(psycopg.sql.Identifier(field), psycopg.sql.SQL("now() + interval '1 day'"))
        db.execute(update, (actor,))
        try:
            with pytest.raises(InsufficientPrivilege):
                snapshot(db, actor)
            assert client.get(route, headers=admin).status_code in (401, 403)
        finally:
            db.execute(statement.format(psycopg.sql.Identifier(field), psycopg.sql.SQL("null")), (actor,))

    async def invalid(*_):
        return {"secret": "must not be returned"}

    async def timeout(cursor, _):
        await cursor.execute("select pg_sleep(3)")
        raise AssertionError("statement timeout was not applied")

    async def pool_failure(*_):
        raise PoolTimeout("must not be returned")

    for replacement, status in [(invalid, 500), (timeout, 503), (pool_failure, 503)]:
        monkeypatch.setattr(admin_overview, "snapshot", replacement)
        result = client.get(route, headers=admin)
        assert (result.status_code, result.json()) == (status, {"detail": "Overview unavailable"})
        assert result.headers["cache-control"] == "private, no-store"


def test_closed_response_schema(db):
    data = snapshot(db)
    data["as_of"] = "2026-12-02T12:00:00+05:30"
    assert AdminOverviewOut.model_validate(data).as_of == datetime(2026, 12, 2, 6, 30, tzinfo=timezone.utc)
    for bad_count in (-1, True, "0", None):
        data["jobs"]["paused"] = bad_count
        with pytest.raises(ValidationError):
            AdminOverviewOut.model_validate(data)
    data["jobs"]["paused"] = 0
    data["escalations"]["recent_pending"] = [
        {"id": str(uuid4()), "created_at": data["as_of"]} for _ in range(6)
    ]
    with pytest.raises(ValidationError):
        AdminOverviewOut.model_validate(data)


def add_ticket(db, status="open", assignee=None):
    return db.execute(
        "insert into public.tickets(customer_id,subject,status,assigned_to_type,assigned_admin_id) "
        "values (%s,'Overview fixture',%s,%s,%s) returning id",
        (CUSTOMER, status, "admin" if assignee else "ai", assignee),
    ).fetchone()[0]


def add_job(db, ticket, status, generation=1, offset=0):
    return db.execute(
        """
        insert into shoppilot_ticket.jobs(
            ticket_id, generation, source, status, available_at, claimed_by,
            claim_token, lease_expires_at, attempt_started_at, started_at,
            attempt_count, completed_at, failure_code)
        select %s, %s, 'created', status, now() + make_interval(secs => delay),
            case when running then gen_random_uuid() end,
            case when running then gen_random_uuid() end,
            case when running then now() + make_interval(secs => delay) end,
            case when running then now() end, case when running then now() end,
            case when running then 1 else 0 end,
            case when terminal then now() end, case when terminal then 'internal_error' end
        from (select %s::text status, %s::integer delay) j
        cross join lateral (select status='running' running, status in ('failed','cancelled') terminal) x
        returning id
        """,
        (ticket, generation, status, offset),
    ).fetchone()[0]


def test_counts_preview_boundaries_and_data_integrity(db):
    with db.transaction(force_rollback=True):
        before = snapshot(db)
        tickets = {status: add_ticket(db, status) for status in before["tickets"]["by_status"]}
        add_job(db, add_ticket(db, "open", assignee=ACTOR), "failed")
        add_job(db, tickets["open"], "failed")
        due = add_job(db, tickets["open"], "queued", generation=2)
        add_job(db, tickets["in_progress"], "cancelled")
        add_job(db, tickets["closed"], "failed")
        add_job(db, add_ticket(db), "queued", offset=600)
        add_job(db, add_ticket(db), "running", offset=600)
        expired = add_job(db, add_ticket(db), "running", offset=-600)
        preview = []
        review_tickets = [ticket for status, ticket in tickets.items() if status not in ("open", "in_progress")]
        review_tickets += [add_ticket(db, "escalated"), add_ticket(db, "escalated")]
        for ticket in review_tickets:
            job = add_job(db, ticket, "failed", generation=2)
            preview.append(db.execute(
                "insert into public.escalations(ticket_id,ticket_job_id,type,proposed_action,created_at) "
                "values (%s,%s,'verify_facts',%s,now()) returning id::text",
                (ticket, job, '{"secret":"must not be disclosed"}'),
            ).fetchone()[0])
        db.execute("update public.escalations set created_at=now()+interval '5 minutes' where id=%s", (preview[0],))
        terminal_job = add_job(db, tickets["closed"], "failed", generation=3)
        db.execute(
            "insert into public.escalations(ticket_id,ticket_job_id,type,status,proposed_action,resolved_at) "
            "values (%s,%s,'verify_facts','superseded','{}',now())",
            (tickets["closed"], terminal_job),
        )
        conversation = db.execute(
            "insert into public.conversations(user_id,title) values (%s,'Overview fixture') returning id",
            (CUSTOMER,),
        ).fetchone()[0]
        db.execute(
            "insert into public.escalations(conversation_id,type,proposed_action) "
            "values (%s,'verify_facts','{}')", (conversation,),
        )
        for status in ("ready", "processing", "failed"):
            db.execute(
                "insert into public.documents(title,storage_path,status,visibility) "
                "values ('Overview fixture',%s,%s,%s)",
                (f"overview-{uuid4()}.pdf", status, "public" if status == "ready" else "internal"),
            )
        with pytest.raises(NotNullViolation), db.transaction():
            db.execute("update shoppilot_ticket.jobs set available_at=null where id=%s", (due,))
        with pytest.raises(CheckViolation), db.transaction():
            db.execute("update shoppilot_ticket.jobs set lease_expires_at=null where id=%s", (expired,))

        # SPI uses the outer statement's timestamp for both the writes and the read.
        db.execute("""
            create function pg_temp.overview_at_boundary(actor uuid, due uuid, expired uuid)
            returns jsonb language plpgsql as $$
            begin
                update shoppilot_ticket.jobs set available_at=statement_timestamp() where id=due;
                update shoppilot_ticket.jobs set lease_expires_at=statement_timestamp() where id=expired;
                return shoppilot_ticket.admin_overview(actor);
            end;
            $$
        """)
        result = db.execute(
            "select pg_temp.overview_at_boundary(%s,%s,%s)", (ACTOR, due, expired),
        ).fetchone()[0]
        assert result["jobs"] == {
            field: count + 1 for field, count in before["jobs"].items()
        }
        expected_status = {field: count + 1 for field, count in before["tickets"]["by_status"].items()}
        expected_status["open"] += 4
        expected_status["escalated"] += 2
        assert result["tickets"] == {
            "by_status": expected_status,
            "by_assignment": {"ai": before["tickets"]["by_assignment"]["ai"] + 9,
                              "admin": before["tickets"]["by_assignment"]["admin"] + 1},
        }
        assert result["documents"] == {field: count + 1 for field, count in before["documents"].items()}
        assert result["escalations"]["pending"] == before["escalations"]["pending"] + 6
        assert [entry["id"] for entry in result["escalations"]["recent_pending"]] == (
            [preview[0]] + sorted(preview[1:])[:4]
        )
        assert all(set(entry) == {"id", "created_at"} for entry in result["escalations"]["recent_pending"])
        again = snapshot(db)
        assert {key: value for key, value in again.items() if key != "as_of"} == {
            key: value for key, value in result.items() if key != "as_of"
        }


def test_disposable_query_plans(db, capsys):
    definition = db.execute("select pg_get_functiondef(%s::regprocedure)", (FUNCTION,)).fetchone()[0]
    definition = definition.replace("\r\n", "\n")
    inner = definition.split("    return (\n", 1)[1].rsplit("\n    );", 1)[0]
    inner = inner.replace("snapshot_at", "statement_timestamp()")
    latest = inner.split("), paused as (", 1)[1].split("), documents as (", 1)[0]
    anti_join = """
        select count(*)
        from shoppilot_ticket.jobs j join public.tickets t on t.id=j.ticket_id
        where j.status in ('failed','cancelled') and t.assigned_to_type='ai'
          and t.status in ('open','in_progress') and not exists (
            select 1 from shoppilot_ticket.jobs newer
            where newer.ticket_id=j.ticket_id and newer.generation>j.generation
          )
    """
    for label, tickets, generations in [("empty", 0, 0), ("small", 10, 1),
                                        ("operational", 1000, 3), ("terminal history", 1200, 80)]:
        with db.transaction(force_rollback=True):
            db.execute("truncate public.tickets, public.documents, public.escalations cascade")
            db.execute("""
                with fixture as (
                    insert into public.tickets(customer_id, subject, status)
                    select %s, 'Overview performance fixture',
                        (case when i %% 5 = 0 then 'open' else 'closed' end)::public.ticket_status
                    from generate_series(1,%s) i returning id
                )
                insert into shoppilot_ticket.jobs(ticket_id, generation, source, status, completed_at, failure_code)
                select id, g, 'historical', 'failed', now(), 'internal_error'
                from fixture cross join generate_series(1,%s) g
            """, (CUSTOMER, tickets, generations))
            if tickets:
                add_job(db, add_ticket(db), "queued")
                add_job(db, add_ticket(db), "running", offset=600)
            db.execute("analyze public.tickets")
            db.execute("analyze shoppilot_ticket.jobs")
            expected = tickets // 5
            assert db.execute(latest).fetchone()[0] == db.execute(anti_join).fetchone()[0] == expected
            assert snapshot(db)["jobs"]["paused"] == expected
            with capsys.disabled():
                print(f"\nOverview benchmark {label}: {tickets} tickets / {tickets * generations} terminal jobs")
                for name, query, params in (
                    ("latest", latest, None), ("anti-join", anti_join, None), ("inner", inner, None),
                    ("function", "select shoppilot_ticket.admin_overview(%s)", (ACTOR,)),
                ):
                    db.execute("set local statement_timeout = '2s'")
                    report = db.execute("explain (analyze, buffers, format json) " + query, params).fetchone()[0][0]
                    plan = report["Plan"]
                    print(f"  {name}: {report['Execution Time']} ms; shared hits {plan['Shared Hit Blocks']}, "
                          f"reads {plan['Shared Read Blocks']}")


def test_concurrent_change_keeps_statement_snapshot(db):
    before = snapshot(db)
    application = "overview-snapshot-" + uuid4().hex
    ticket = None
    storage_path = f"overview-{uuid4()}.pdf"

    def read():
        with psycopg.connect(API_DATABASE_URL, application_name=application) as api:
            api.execute("set local statement_timeout='8s'")
            return snapshot(api)

    try:
        with ThreadPoolExecutor(max_workers=1) as runner:
            with db.transaction():
                db.execute("lock table public.documents in access exclusive mode")
                result = runner.submit(read)
                deadline = monotonic() + 5
                while not db.execute(
                    "select exists(select from pg_stat_activity "
                    "where application_name=%s and wait_event_type='Lock')", (application,),
                ).fetchone()[0]:
                    assert monotonic() < deadline, "Overview did not wait on the fixture lock"
                    db.execute("select pg_stat_clear_snapshot()")
                    sleep(0.02)
                ticket = add_ticket(db)
                db.execute(
                    "insert into public.documents(title,storage_path) values ('Overview fixture',%s)",
                    (storage_path,),
                )
            blocked_snapshot = result.result(timeout=5)
        after = snapshot(db)
        assert blocked_snapshot["tickets"] == before["tickets"]
        assert blocked_snapshot["documents"] == before["documents"]
        assert after["tickets"]["by_status"]["open"] == before["tickets"]["by_status"]["open"] + 1
        assert after["documents"]["processing"] == before["documents"]["processing"] + 1
    finally:
        db.execute("delete from public.documents where storage_path=%s", (storage_path,))
        if ticket is not None:
            db.execute("delete from public.tickets where id=%s", (ticket,))
