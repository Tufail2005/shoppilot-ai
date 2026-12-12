import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from math import ceil
from statistics import median
from threading import Event
from time import monotonic, sleep
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import anyio
import jwt
import psycopg
import pytest
from fastapi import HTTPException
from psycopg import sql
from psycopg.errors import InsufficientPrivilege, InvalidParameterValue
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from app.repositories import admin_workspaces as repository
from app.schemas.admin_workspaces import AIOperationsOut, AdminDocumentListOut
from app.services import admin_workspaces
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
DOCUMENT_FUNCTION = (
    "shoppilot_ticket.admin_document_list("
    "uuid,integer,integer,public.document_status,public.document_visibility,uuid)"
)
AI_FUNCTION = "shoppilot_ticket.admin_ai_operations(uuid)"
ACTIVE_FUNCTION = "shoppilot_ticket.account_is_active(uuid)"
OVERVIEW_FUNCTION = "shoppilot_ticket.admin_overview(uuid)"
PACIFIC = "America/Los_Angeles"


@pytest.fixture
def db():
    _require_isolated_stack()
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        yield conn


def document_page(conn, actor=ACTOR, limit=20, offset=0, status=None, visibility=None, document_id=None):
    return conn.execute(
        "select shoppilot_ticket.admin_document_list(%s,%s,%s,%s,%s,%s)",
        (actor, limit, offset, status, visibility, document_id),
    ).fetchone()[0]


def ai_operations(conn, actor=ACTOR):
    return conn.execute("select shoppilot_ticket.admin_ai_operations(%s)", (actor,)).fetchone()[0]


def add_document(conn, *, title="Workspace fixture", status="ready", visibility="internal",
                 created_at=None, failure_stage=None, failure_message=None,
                 claim_seconds=None, storage_path=None):
    failure = (failure_stage, failure_message) if status == "failed" else (None, None)
    claim = (
        (uuid4(), datetime.now(timezone.utc) + timedelta(seconds=claim_seconds))
        if claim_seconds is not None else (None, None)
    )
    return conn.execute(
        """
        insert into public.documents(
            title, storage_path, status, visibility, created_at, updated_at,
            failure_stage, failure_message, ingestion_attempt, ingestion_expires_at)
        values (%s,%s,%s,%s,coalesce(%s,now()),now(),%s,%s,%s,%s)
        returning id
        """,
        (
            title, storage_path or f"workspace-{uuid4()}.pdf", status, visibility, created_at,
            failure[0], failure[1], claim[0], claim[1],
        ),
    ).fetchone()[0]


def add_ticket(conn, status="open", assignee=None):
    return conn.execute(
        "insert into public.tickets(customer_id,subject,status,assigned_to_type,assigned_admin_id) "
        "values (%s,'Workspace fixture',%s,%s,%s) returning id",
        (CUSTOMER, status, "admin" if assignee else "ai", assignee),
    ).fetchone()[0]


def add_job(conn, ticket, status, generation=1, offset=0):
    return conn.execute(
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


def add_budget(conn, scope, *, minute_start=None, day_start=None,
               requests_minute=5, tokens_minute=700, requests_day=9,
               cooldown_until="-infinity"):
    conn.execute(
        """
        insert into shoppilot_guardrail.provider_budget(
            quota_group, model, rpm, tpm, rpd, max_active, minute_start, day_start,
            requests_minute, tokens_minute, requests_day, cooldown_until)
        values (%s,%s,10,1000,100,2,coalesce(%s,'-infinity'),coalesce(%s,'-infinity'),
            %s,%s,%s,%s)
        """,
        (scope, f"workspace-{scope}-{uuid4()}", minute_start, day_start,
         requests_minute, tokens_minute, requests_day, cooldown_until),
    )


def test_function_acl_and_rls(queue_db):
    db, worker_dsn = queue_db
    for function in (DOCUMENT_FUNCTION, AI_FUNCTION, ACTIVE_FUNCTION, OVERVIEW_FUNCTION):
        assert db.execute(
            "select prosecdef, provolatile, proconfig, pg_get_userbyid(proowner) "
            "from pg_proc where oid=%s::regprocedure", (function,),
        ).fetchone() == (True, "s", ['search_path=""'], "postgres")
        assert db.execute(
            "select array_agg(rolname order by rolname) from pg_roles "
            "where not rolsuper and rolname <> 'postgres' and has_function_privilege(oid,%s,'EXECUTE')",
            (function,),
        ).fetchone() == (["shoppilot_api"],)
        assert db.execute(
            "select role.rolname, acl.is_grantable from pg_proc p cross join lateral aclexplode(p.proacl) acl "
            "left join pg_roles role on role.oid=acl.grantee where p.oid=%s::regprocedure "
            "and acl.privilege_type='EXECUTE' order by role.rolname",
            (function,),
        ).fetchall() == [("postgres", False), ("shoppilot_api", False)]
        for role in ("anon", "authenticated", "service_role", "shoppilot_ticket_worker"):
            assert not db.execute(
                "select has_function_privilege(%s,%s,'EXECUTE')", (role, function),
            ).fetchone()[0]
    for schema, count in [("public", 19), ("shoppilot_ticket", 8),
                          ("shoppilot_guardrail", 7), ("shoppilot_checkpoint", 5)]:
        assert db.execute(
            "select count(*), count(*) filter (where relrowsecurity) from pg_class "
            "where relnamespace=%s::regnamespace and relkind in ('r','p')", (schema,),
        ).fetchone() == (count, count)
    with psycopg.connect(worker_dsn, autocommit=True) as worker:
        for call in (
            "select shoppilot_ticket.admin_document_list(%s,20,0,null,null,null)",
            "select shoppilot_ticket.admin_ai_operations(%s)",
            "select shoppilot_ticket.admin_overview(%s)",
            "select shoppilot_ticket.account_is_active(%s)",
        ):
            with pytest.raises(InsufficientPrivilege):
                worker.execute(call, (ACTOR,))


@pytest.mark.parametrize("actor", [None, CUSTOMER, str(uuid4())])
def test_invalid_database_actor(db, actor):
    for call, params in (
        ("select shoppilot_ticket.admin_document_list(%s,20,0,null,null,null)", (actor,)),
        ("select shoppilot_ticket.admin_ai_operations(%s)", (actor,)),
    ):
        api = psycopg.connect(API_DATABASE_URL)
        try:
            with pytest.raises(InsufficientPrivilege):
                api.execute(call, params)
        finally:
            api.close()


@pytest.mark.parametrize("limit,offset", [(0, 0), (51, 0), (-1, 0), (20, -1), (20, 100001)])
def test_database_rejects_invalid_pagination(db, limit, offset):
    with psycopg.connect(API_DATABASE_URL) as api, pytest.raises(InvalidParameterValue):
        document_page(api, ACTOR, limit=limit, offset=offset)


@pytest.fixture
def bearer_accounts(db):
    key = os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    created = []
    with httpx.Client(base_url=LOCAL_SUPABASE_URL, headers=headers, timeout=10) as auth:
        try:
            for role in ("admin", "customer"):
                email = f"workspace-{uuid4()}@example.test"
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
                account = (actor, {"Authorization": f"Bearer {response.json()['access_token']}"})
                if role == "admin":
                    admin = account
                else:
                    customer = account
            yield admin, customer
        finally:
            for actor in created:
                assert auth.delete(f"/auth/v1/admin/users/{actor}").status_code in (200, 204)


def test_legacy_commerce_rechecks_issued_bearers(db, client, bearer_accounts):
    (admin_id, admin), (customer_id, _) = bearer_accounts
    ticket = db.execute(
        "insert into public.tickets(customer_id,subject) values (%s,'Inactive bearer fixture') returning id",
        (customer_id,),
    ).fetchone()[0]
    body = {"subject": "Inactive account must not create a ticket", "client_request_id": str(uuid4())}
    try:
        for actor, headers in bearer_accounts:
            paths = ("/orders", "/tickets", f"/tickets/{ticket}", f"/tickets/{ticket}/messages")
            for path in paths:
                response = client.get(path, headers=headers)
                assert response.status_code == 200
                assert response.headers["cache-control"] == "private, no-store"
            for field in ("banned_until", "deleted_at"):
                statement = sql.SQL("update auth.users set {} = {} where id=%s")
                db.execute(statement.format(sql.Identifier(field), sql.SQL("now() + interval '1 day'")), (actor,))
                try:
                    for path in (*paths, f"/tickets/{ticket}/processing"):
                        response = client.get(path, headers=headers)
                        assert response.status_code in (401, 403), (path, field, response.status_code)
                        assert "no-store" in response.headers["cache-control"]
                    assert client.post("/tickets", headers=headers, json=body).status_code in (401, 403)
                    assert client.patch(f"/tickets/{ticket}", headers=headers, json={"priority": "urgent"}).status_code in (401, 403)
                    reply = {"client_message_id": str(uuid4()), "in_reply_to_message_id": str(uuid4()), "content": "Blocked reply"}
                    assert client.post(f"/tickets/{ticket}/messages", headers=headers, json=reply).status_code in (401, 403)
                finally:
                    db.execute(statement.format(sql.Identifier(field), sql.SQL("null")), (actor,))
        db.execute("update public.profiles set role='customer' where id=%s", (admin_id,))
        assert client.patch(f"/tickets/{ticket}", headers=admin, json={"priority": "urgent"}).status_code == 403
        assert db.execute("select priority from public.tickets where id=%s", (ticket,)).fetchone() != ("urgent",)
        assert db.execute("select count(*) from public.tickets where subject=%s", (body["subject"],)).fetchone() == (0,)
        assert db.execute("select count(*) from public.ticket_messages where ticket_id=%s", (ticket,)).fetchone() == (0,)
    finally:
        db.execute("delete from public.tickets where id=%s", (ticket,))


def test_active_account_boolean(db, bearer_accounts):
    (actor, _), _ = bearer_accounts
    with psycopg.connect(API_DATABASE_URL, autocommit=True) as api:
        for subject, expected in ((None, False), (uuid4(), False), (actor, True)):
            assert api.execute("select shoppilot_ticket.account_is_active(%s)", (subject,)).fetchone() == (expected,)
        for banned_until, deleted_at, expected in (
            ("now() + interval '1 day'", "null", False),
            ("now()", "null", True),
            ("null", "now()", False),
        ):
            db.execute(sql.SQL("update auth.users set banned_until={}, deleted_at={} where id=%s").format(
                sql.SQL(banned_until), sql.SQL(deleted_at),
            ), (actor,))
            try:
                assert api.execute("select shoppilot_ticket.account_is_active(%s)", (actor,)).fetchone() == (expected,)
            finally:
                db.execute("update auth.users set banned_until=null, deleted_at=null where id=%s", (actor,))


def test_role_gated_endpoints_recheck_issued_bearers(db, client, bearer_accounts, monkeypatch):
    from app.repositories import profiles

    (actor, admin), (customer_id, customer) = bearer_accounts
    target = uuid4()
    stale = {"expected_state": "0" * 64, "client_request_id": str(uuid4())}
    admin_ticket = f"/admin/tickets/{target}"
    escalation = f"/admin/escalations/{target}"
    admin_calls = [
        ("GET", path, None) for path in (
            "/admin/documents", "/admin/overview", "/admin/ai-operations", "/admin/escalations",
            escalation, f"{admin_ticket}/handoff-state",
        )
    ] + [
        ("POST", f"{admin_ticket}/takeover", stale),
        ("POST", f"{admin_ticket}/messages", stale | {"visibility": "customer", "content": "Reply"}),
        ("POST", f"{admin_ticket}/messages", stale | {"visibility": "internal", "content": "Private note"}),
        ("POST", f"{admin_ticket}/return-to-ai", stale | {"reason_code": "customer_followup", "input_message_id": str(target)}),
    ] + [
        ("POST", f"{escalation}/{action}", {
            "expected_fingerprint": "0" * 64, "client_request_id": str(uuid4()), **fields,
        })
        for action, fields in (("approve", {}), ("reject", {"reason": "Synthetic review"}), ("acknowledge", {}))
    ]
    shared_calls = [("GET", "/me", None), ("POST", "/rag/query", {"query": "Protected fixture"})]
    customer_calls = [
        ("GET", "/conversations", None),
        ("POST", f"/conversations/{target}/messages", {"client_message_id": str(uuid4()), "message": "Blocked chat"}),
    ]
    assert client.get("/me", headers=admin).status_code == 200
    assert client.get("/me", headers=customer).status_code == 200
    conversations = client.get("/conversations", headers=customer)
    assert conversations.status_code == 200
    assert conversations.headers["cache-control"] == "private, no-store"
    assert client.get("/admin/escalations", headers=admin).status_code == 200

    def assert_denied(calls, headers, expected):
        for method, path, json_body in calls:
            response = client.request(method, path, headers=headers, json=json_body)
            assert response.status_code in expected, (method, path, response.status_code)
            if method == "GET":
                assert "no-store" in response.headers["cache-control"]

    for subject, headers, calls in ((actor, admin, admin_calls), (customer_id, customer, customer_calls)):
        for column in ("banned_until", "deleted_at"):
            query = sql.SQL("update auth.users set {}=now()+interval '1 day' where id=%s")
            db.execute(query.format(sql.Identifier(column)), (subject,))
            try:
                assert_denied(calls + shared_calls, headers, (401, 403))
            finally:
                db.execute(sql.SQL("update auth.users set {}=null where id=%s").format(sql.Identifier(column)), (subject,))
        expired = jwt.encode(
            {"sub": subject, "role": "authenticated", "aud": "authenticated", "exp": 1},
            LOCAL_JWT_SECRET, algorithm="HS256",
        )
        assert_denied(calls + shared_calls, {"Authorization": f"Bearer {expired}"}, (401,))

    db.execute("update public.profiles set role='customer' where id=%s", (actor,))
    assert_denied(admin_calls, admin, (403,))
    assert db.execute("select count(*) from public.conversations where id=%s", (target,)).fetchone() == (0,)

    async def unavailable(*_, **__):
        raise psycopg.OperationalError("private dependency failure text")

    monkeypatch.setattr(profiles, "is_active_account", unavailable)
    response = client.get("/orders", headers=customer)
    assert response.status_code == 503 and response.json() == {"detail": "Database temporarily unavailable"}
    assert response.headers["cache-control"] == "private, no-store"
    response = client.get("/admin/overview", headers=admin)
    assert response.status_code == 503 and response.json() == {"detail": "Overview unavailable"}


def test_authenticated_reads_and_account_rechecks(db, client, bearer_accounts, monkeypatch):
    (actor, admin), (_, customer) = bearer_accounts
    for route in ("/admin/documents", "/admin/ai-operations"):
        for headers, status in [({}, 401), (customer, 403), (admin, 200)]:
            result = client.get(route, headers=headers)
            assert result.status_code == status
            assert result.headers["cache-control"] == "private, no-store"
        assert client.get(route, headers=admin, params={"actor": ACTOR}).status_code == 422
    assert client.get("/admin/documents", headers=admin).json()["as_of"].endswith("Z")
    expired = jwt.encode(
        {"sub": actor, "role": "authenticated", "aud": "authenticated", "exp": 1},
        LOCAL_JWT_SECRET, algorithm="HS256",
    )
    assert client.get("/admin/documents", headers={"Authorization": f"Bearer {expired}"}).status_code == 401

    db.execute("update public.profiles set role='customer' where id=%s", (actor,))
    for route in ("/admin/documents", "/admin/ai-operations"):
        assert client.get(route, headers=admin).status_code == 403
    db.execute("update public.profiles set role='admin' where id=%s", (actor,))
    for field in ("banned_until", "deleted_at"):
        statement = sql.SQL("update auth.users set {} = {} where id=%s")
        db.execute(statement.format(sql.Identifier(field), sql.SQL("now() + interval '1 day'")), (actor,))
        try:
            with pytest.raises(InsufficientPrivilege):
                document_page(db, actor)
            for route in ("/admin/documents", "/admin/ai-operations"):
                assert client.get(route, headers=admin).status_code in (401, 403)
        finally:
            db.execute(statement.format(sql.Identifier(field), sql.SQL("null")), (actor,))

    async def invalid(*_):
        return {"secret": "must not be returned"}

    async def timeout(cursor, *_):
        await cursor.execute("select pg_sleep(3)")
        raise AssertionError("statement timeout was not applied")

    async def pool_failure(*_):
        raise PoolTimeout("must not be returned")

    for name, replacement, detail, status in [
        ("document_list", invalid, "Documents unavailable", 500),
        ("document_list", timeout, "Documents unavailable", 503),
        ("document_list", pool_failure, "Documents unavailable", 503),
        ("ai_operations", invalid, "AI operations unavailable", 500),
        ("ai_operations", timeout, "AI operations unavailable", 503),
        ("ai_operations", pool_failure, "AI operations unavailable", 503),
    ]:
        route = "/admin/documents" if name == "document_list" else "/admin/ai-operations"
        with monkeypatch.context() as patch:
            patch.setattr(repository, name, replacement)
            result = client.get(route, headers=admin)
        assert (result.status_code, result.json()) == (status, {"detail": detail})
        assert result.headers["cache-control"] == "private, no-store"


def test_existing_document_mutations_recheck_banned_and_deleted_bearer(db, client, bearer_accounts):
    (actor, admin), _ = bearer_accounts
    document = add_document(db, visibility="internal")
    storage_path = f"workspace-upload-{uuid4()}.pdf"
    try:
        assert client.patch(
            f"/admin/documents/{document}", headers=admin, json={"visibility": "public"},
        ).status_code == 200
        for field in ("banned_until", "deleted_at"):
            statement = sql.SQL("update auth.users set {} = {} where id=%s")
            db.execute(statement.format(sql.Identifier(field), sql.SQL("now() + interval '1 day'")), (actor,))
            try:
                before = db.execute("select count(*) from public.documents").fetchone()[0]
                patch = client.patch(
                    f"/admin/documents/{document}", headers=admin, json={"visibility": "internal"},
                )
                delete = client.delete(f"/admin/documents/{document}", headers=admin)
                post = client.post(
                    "/admin/documents", headers=admin,
                    files={"file": ("blocked.pdf", b"%PDF-1.4", "application/pdf")},
                    data={"visibility": "internal"},
                )
                assert patch.status_code in (401, 403)
                assert delete.status_code in (401, 403)
                assert post.status_code in (401, 403)
                assert db.execute(
                    "select visibility from public.documents where id=%s", (document,),
                ).fetchone() == ("public",)
                assert db.execute(
                    "select count(*) from public.documents where storage_path=%s", (storage_path,),
                ).fetchone() == (0,)
                assert db.execute("select count(*) from public.documents").fetchone()[0] == before
            finally:
                db.execute(statement.format(sql.Identifier(field), sql.SQL("null")), (actor,))

        db.execute("update public.profiles set role='customer' where id=%s", (actor,))
        try:
            assert client.patch(
                f"/admin/documents/{document}", headers=admin, json={"visibility": "internal"},
            ).status_code == 403
            assert client.delete(f"/admin/documents/{document}", headers=admin).status_code == 403
            assert client.post(
                "/admin/documents", headers=admin,
                files={"file": ("blocked.pdf", b"%PDF-1.4", "application/pdf")},
                data={"visibility": "internal"},
            ).status_code == 403
        finally:
            db.execute("update public.profiles set role='admin' where id=%s", (actor,))
        expired = {"Authorization": "Bearer " + jwt.encode(
            {"sub": actor, "role": "authenticated", "aud": "authenticated", "exp": 1},
            LOCAL_JWT_SECRET, algorithm="HS256",
        )}
        assert client.patch(
            f"/admin/documents/{document}", headers=expired, json={"visibility": "internal"},
        ).status_code == 401
        assert client.delete(f"/admin/documents/{document}", headers=expired).status_code == 401
        assert client.post(
            "/admin/documents", headers=expired,
            files={"file": ("blocked.pdf", b"%PDF-1.4", "application/pdf")},
            data={"visibility": "internal"},
        ).status_code == 401
        assert db.execute(
            "select visibility from public.documents where id=%s", (document,),
        ).fetchone() == ("public",)
    finally:
        db.execute("delete from public.documents where id=%s or storage_path=%s", (document, storage_path))


def test_document_filters_pagination_total_and_ordering(db):
    with db.transaction(force_rollback=True):
        db.execute("delete from public.documents")
        base = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        ready_public = [
            add_document(db, title=f"ready-{index}", status="ready", visibility="public",
                         created_at=base + timedelta(minutes=index)) for index in range(3)
        ]
        add_document(db, title="ready-internal", status="ready", visibility="internal",
                     created_at=base - timedelta(minutes=1))
        add_document(db, title="failed-public", status="failed", visibility="public",
                     created_at=base + timedelta(minutes=5),
                     failure_stage="text_extraction", failure_message="secret provider text")
        first = document_page(db)
        assert first["total"] == 5
        assert first["limit"] == 20 and first["offset"] == 0
        assert [entry["title"] for entry in first["items"]] == [
            "failed-public", "ready-2", "ready-1", "ready-0", "ready-internal",
        ]
        assert document_page(db, limit=2)["items"][0]["title"] == "failed-public"
        assert document_page(db, limit=2, offset=2)["items"][0]["title"] == "ready-1"
        assert document_page(db, limit=2, offset=4)["items"][0]["title"] == "ready-internal"
        empty = document_page(db, limit=2, offset=4, status="failed")
        assert empty["total"] == 1 and empty["items"] == []
        assert document_page(db, status="ready", visibility="public")["total"] == 3
        assert document_page(db, status="failed", visibility="internal")["total"] == 0
        exact = document_page(db, document_id=ready_public[1])
        assert exact["total"] == 1 and exact["items"][0]["id"] == str(ready_public[1])
        assert document_page(db, status="ready", document_id=ready_public[1])["total"] == 1
        assert document_page(db, status="failed", document_id=ready_public[1])["total"] == 0
        assert all(
            set(entry) == {"id", "title", "visibility", "status", "version",
                           "created_at", "updated_at", "failure_stage", "ingestion_claim"}
            for entry in first["items"]
        )


def test_claim_observation_and_failure_projection(db, client, bearer_accounts):
    (_, admin), _ = bearer_accounts
    documents = []
    try:
        documents.append(add_document(db, status="processing", claim_seconds=600))
        documents.append(add_document(db, status="processing", claim_seconds=-600))
        documents.append(add_document(db, status="processing"))
        documents.append(add_document(db, status="ready"))
        failed = add_document(db, status="failed", failure_stage="text_extraction",
                              failure_message="internal provider detail")
        documents.append(failed)
        unknown = add_document(db, status="failed", failure_stage="legacy_stage",
                               failure_message="legacy internal detail")
        documents.append(unknown)
        claims = {str(entry): document_page(db, document_id=entry)["items"][0]["ingestion_claim"]
                  for entry in documents}
        assert claims[str(documents[0])] == "live"
        assert claims[str(documents[1])] == "expired"
        assert claims[str(documents[2])] == "unclaimed"
        assert claims[str(documents[3])] is None
        known = client.get("/admin/documents", headers=admin, params={"id": failed}).json()["items"][0]
        assert known["failure_message"] == "Text could not be extracted from the PDF."
        assert "internal provider detail" not in known["failure_message"]
        generic = client.get("/admin/documents", headers=admin, params={"id": unknown}).json()["items"][0]
        assert generic["failure_message"] == "Document ingestion failed for an unreported reason."
    finally:
        db.execute("delete from public.documents where id = any(%s::uuid[])", (documents,))


def test_document_list_query_contract(db, client, bearer_accounts):
    (_, admin), _ = bearer_accounts
    for params in (
        {"limit": 0}, {"limit": 51}, {"offset": -1}, {"offset": 100001},
        {"status": "unknown"}, {"visibility": "unknown"}, {"id": "not-a-uuid"},
        {"title": "search"},
    ):
        assert client.get("/admin/documents", headers=admin, params=params).status_code == 422
    assert client.get(
        "/admin/documents", headers=admin, params=[("limit", 1), ("limit", 2)],
    ).status_code == 422
    data = client.get("/admin/documents", headers=admin).json()
    assert set(data) == {"as_of", "limit", "offset", "total", "items"}
    data["items"] = [{"id": str(uuid4())}]
    with pytest.raises(ValidationError):
        AdminDocumentListOut.model_validate(data)


def test_closed_workspace_schemas(db):
    page = document_page(db)
    page["extra"] = True
    with pytest.raises(ValidationError):
        AdminDocumentListOut.model_validate(page)
    page.pop("extra")
    page["items"] = [{"id": str(uuid4()), "title": "x", "visibility": "public",
                      "status": "ready", "version": 1, "created_at": page["as_of"],
                      "updated_at": page["as_of"], "failure_stage": None,
                      "failure_message": None, "ingestion_claim": None, "extra": True}]
    with pytest.raises(ValidationError):
        AdminDocumentListOut.model_validate(page)

    data = ai_operations(db)
    assert set(data) == {"as_of", "queue", "budgets"}
    assert set(data["queue"]) == {
        "active", "due_queued", "delayed_queued", "running_live", "running_expired",
        "paused", "global_limit", "available_slots", "diagnostics",
    }
    if data["queue"]["diagnostics"]:
        assert set(data["queue"]["diagnostics"][0]) == {
            "ticket_id", "generation", "status", "attempt_count", "available_at",
            "lease_expires_at", "failure_code", "updated_at",
        }
    base = {
        "as_of": data["as_of"], "queue": data["queue"],
        "budgets": [entry.model_dump() for entry in admin_workspaces._budget_entries([])],
        "worker_health": "unknown", "metrics": None,
    }
    AIOperationsOut.model_validate(base)
    with pytest.raises(ValidationError):
        AIOperationsOut.model_validate({**base, "worker_health": "healthy"})
    with pytest.raises(ValidationError):
        AIOperationsOut.model_validate({**base, "budgets": base["budgets"][:1]})
    with pytest.raises(ValidationError):
        AIOperationsOut.model_validate({**base, "extra": True})


def test_budget_normalization_and_malformed_policy():
    assert [(entry.scope, entry.state, entry.policy) for entry in admin_workspaces._budget_entries([])] == [
        ("generation", "not_configured", None), ("embedding", "not_configured", None),
    ]
    with pytest.raises(HTTPException) as unknown_scope:
        admin_workspaces._budget_entries([{"scope": "other"}])
    assert unknown_scope.value.status_code == 500
    with pytest.raises(HTTPException) as malformed:
        admin_workspaces._budget_entries([{"scope": "generation", "model": ""}])
    assert malformed.value.status_code == 500


def test_queue_counts_diagnostics_and_budget_order(db, client, bearer_accounts):
    (_, admin), _ = bearer_accounts
    with db.transaction(force_rollback=True):
        db.execute("delete from shoppilot_guardrail.provider_permits")
        db.execute("delete from shoppilot_guardrail.provider_budget")
        db.execute("delete from public.tickets")
        now = datetime.now(timezone.utc)
        pacific = ZoneInfo(PACIFIC)
        today = now.astimezone(pacific).date()
        add_budget(db, "embedding", minute_start=now, day_start=today)
        add_budget(db, "generation", minute_start=now - timedelta(minutes=2),
                   day_start=today, cooldown_until=now + timedelta(minutes=3))
        db.execute(
            "insert into shoppilot_guardrail.provider_permits(quota_group,minute_start,reserved_tokens,expires_at) "
            "values ('generation',%s,10,now()+interval '1 minute')", (now,),
        )
        due = add_ticket(db)
        add_job(db, due, "queued", offset=-60)
        delayed = add_ticket(db)
        add_job(db, delayed, "queued", offset=600)
        live = add_ticket(db)
        add_job(db, live, "running", offset=600)
        expired = add_ticket(db)
        add_job(db, expired, "running", offset=-600)
        add_job(db, add_ticket(db), "running", offset=-900)
        paused = add_ticket(db)
        add_job(db, paused, "failed")
        data = ai_operations(db)
        assert data["queue"]["active"] == 5
        assert data["queue"]["due_queued"] == 1
        assert data["queue"]["delayed_queued"] == 1
        assert data["queue"]["running_live"] == 1
        assert data["queue"]["running_expired"] == 2
        assert data["queue"]["paused"] == 1
        assert data["queue"]["global_limit"] == 256
        assert data["queue"]["available_slots"] == 251
        assert [entry["status"] for entry in data["queue"]["diagnostics"]] == [
            "running", "running", "queued",
        ]
        assert data["queue"]["diagnostics"][-1]["ticket_id"] == str(delayed)
        assert all(
            set(entry) == {"ticket_id", "generation", "status", "attempt_count", "available_at",
                           "lease_expires_at", "failure_code", "updated_at"}
            for entry in data["queue"]["diagnostics"]
        )

        response = client.get("/admin/ai-operations", headers=admin)
        assert response.status_code == 200
        budgets = response.json()["budgets"]
        assert [entry["scope"] for entry in budgets] == ["generation", "embedding"]
        assert all(entry["state"] == "not_configured" for entry in budgets)
        normalized = admin_workspaces._budget_entries(data["budgets"])
        assert [(entry.scope, entry.state) for entry in normalized] == [
            ("generation", "configured"), ("embedding", "configured"),
        ]
        generation = normalized[0].policy
        assert generation.requests_minute == 0
        assert generation.charged_input_tokens_minute == 0
        assert generation.requests_day == 9
        assert generation.active_permits == 1
        assert generation.cooldown_state == "active"
        assert generation.pacific_day == today
        expected_reset = datetime.combine(
            today + timedelta(days=1), datetime.min.time(), tzinfo=pacific,
        ).astimezone(timezone.utc)
        assert generation.day_resets_at.astimezone(timezone.utc) == expected_reset
        assert normalized[1].policy.active_permits == 0
        assert normalized[1].policy.requests_minute == 5
        assert normalized[1].policy.requests_day == 9
        assert response.json()["worker_health"] == "unknown"
        assert response.json()["metrics"] is not None
        assert response.json()["metrics"]["as_of"] != response.json()["as_of"]


def test_budget_reset_anchors_mirror_admission(db):
    with db.transaction(force_rollback=True):
        db.execute("delete from shoppilot_guardrail.provider_permits")
        db.execute("delete from shoppilot_guardrail.provider_budget")
        future = datetime(2030, 1, 1, tzinfo=timezone.utc)
        add_budget(db, "generation", minute_start=future, day_start=date(2027, 3, 14))
        add_budget(db, "embedding", minute_start=datetime.now(timezone.utc) - timedelta(hours=2),
                   day_start=date(2020, 1, 1))
        result = db.execute(
            """
            select shoppilot_ticket.admin_ai_operations(%s) r,
                (select to_jsonb(b) from shoppilot_guardrail.provider_budget b
                 where b.quota_group='generation') g,
                (select to_jsonb(b) from shoppilot_guardrail.provider_budget b
                 where b.quota_group='embedding') e,
                date_trunc('minute', statement_timestamp()) m,
                (statement_timestamp() at time zone 'America/Los_Angeles')::date d
            """,
            (ACTOR,),
        ).fetchone()
        data, generation, embedding, minute, pacific_day = result
        generation_out = next(entry for entry in data["budgets"] if entry["scope"] == "generation")
        embedding_out = next(entry for entry in data["budgets"] if entry["scope"] == "embedding")
        assert datetime.fromisoformat(generation_out["minute_resets_at"]).astimezone(timezone.utc) == (
            future + timedelta(minutes=1)
        )
        assert generation_out["requests_minute"] == 5
        assert generation_out["pacific_day"] == "2027-03-14"
        assert datetime.fromisoformat(generation_out["day_resets_at"]).astimezone(timezone.utc) == (
            datetime(2027, 3, 15, 7, tzinfo=timezone.utc)
        )
        assert datetime.fromisoformat(embedding_out["minute_resets_at"]).astimezone(timezone.utc) == (
            minute + timedelta(minutes=1)
        )
        assert embedding_out["requests_minute"] == 0
        assert embedding_out["charged_input_tokens_minute"] == 0
        assert embedding_out["requests_day"] == 0
        assert embedding_out["pacific_day"] == pacific_day.isoformat()

        # Equality keeps the counters, exactly like the admission predicate.
        db.execute(
            "update shoppilot_guardrail.provider_budget set minute_start=date_trunc('minute',now()), "
            "day_start=(now() at time zone 'America/Los_Angeles')::date where quota_group='generation'"
        )
        equal = db.execute(
            "select shoppilot_ticket.admin_ai_operations(%s) r, "
            "date_trunc('minute',statement_timestamp()) m", (ACTOR,),
        ).fetchone()
        equal_generation = next(entry for entry in equal[0]["budgets"]
                                if entry["scope"] == "generation")
        assert equal_generation["requests_minute"] == 5
        assert equal_generation["requests_day"] == 9
        assert datetime.fromisoformat(equal_generation["minute_resets_at"]).astimezone(timezone.utc) == (
            equal[1] + timedelta(minutes=1)
        )


def test_serving_metrics_copy_failure_is_null(client, bearer_accounts, monkeypatch):
    (_, admin), _ = bearer_accounts
    with monkeypatch.context() as patch:
        patch.setattr(admin_workspaces.provider_metrics, "snapshot",
                      lambda: (_ for _ in ()).throw(RuntimeError("copy failed")))
        response = client.get("/admin/ai-operations", headers=admin)
    assert response.status_code == 200
    assert response.json()["metrics"] is None
    assert response.json()["worker_health"] == "unknown"


def test_concurrent_document_write_keeps_statement_snapshot(db):
    before = document_page(db)
    application = "workspace-snapshot-" + uuid4().hex
    storage_path = f"workspace-concurrent-{uuid4()}.pdf"

    def read():
        with psycopg.connect(API_DATABASE_URL, application_name=application) as api:
            api.execute("set local statement_timeout='8s'")
            return document_page(api)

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
                    assert monotonic() < deadline, "Document list did not wait on the fixture lock"
                    db.execute("select pg_stat_clear_snapshot()")
                    sleep(0.02)
                db.execute(
                    "insert into public.documents(title,storage_path,status) "
                    "values ('Workspace fixture',%s,'ready')", (storage_path,),
                )
            blocked = result.result(timeout=5)
        after = document_page(db)
        assert blocked["total"] == before["total"]
        assert storage_path not in {entry["id"] for entry in blocked["items"]}
        assert after["total"] == before["total"] + 1
        assert after["items"][0]["title"] == "Workspace fixture"
    finally:
        db.execute("delete from public.documents where storage_path=%s", (storage_path,))


@pytest.fixture
def workspace_corpus(db):
    title = "Workspace benchmark " + uuid4().hex
    subject = "Workspace benchmark " + uuid4().hex
    documents, tickets = 1000, 500
    before = document_page(db)["total"]
    try:
        db.execute(
            "insert into public.documents(title,storage_path,status,visibility) "
            "select %s||' '||i, %s||'-'||i||'.pdf', "
            "((array['ready','processing','failed'])[1+i%%3])::public.document_status, "
            "((array['public','internal'])[1+i%%2])::public.document_visibility "
            "from generate_series(1,%s) i", (title, title, documents),
        )
        db.execute(
            "with t as (insert into public.tickets(customer_id,subject,status) "
            "select %s,%s,'open'::public.ticket_status from generate_series(1,%s) returning id) "
            "insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,completed_at,failure_code) "
            "select id,1,'historical','failed',now(),'internal_error' from t",
            (CUSTOMER, subject, tickets),
        )
        for table in ("public.documents", "public.tickets", "shoppilot_ticket.jobs"):
            db.execute(f"analyze {table}")
        assert document_page(db)["total"] == before + documents
        yield
    finally:
        db.execute("delete from public.documents where title like %s", (title + "%",))
        db.execute("delete from public.tickets where subject=%s", (subject,))


def test_concurrent_read_measurement(db, workspace_corpus, capsys):
    application = "workspace-benchmark-" + uuid4().hex
    calls = (
        ("documents", "select shoppilot_ticket.admin_document_list(%s,20,0,null,null,null)"),
        ("operations", "select shoppilot_ticket.admin_ai_operations(%s)"),
    )
    with capsys.disabled():
        print("\nWorkspace benchmark: 1000 documents, 500 tickets / 500 terminal jobs")

    def worker(call):
        latencies = []
        with psycopg.connect(API_DATABASE_URL, application_name=application) as api:
            for _ in range(10):
                started = monotonic()
                api.execute(call, (ACTOR,)).fetchone()
                latencies.append((monotonic() - started) * 1000)
        return latencies

    for name, call in calls:
        with db.transaction():
            db.execute("set local statement_timeout='2s'")
            report = db.execute("explain (analyze, buffers, format json) " + call, (ACTOR,)).fetchone()[0][0]
        plan = report["Plan"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            times = sorted(v for part in pool.map(worker, [call] * 8) for v in part)
        with capsys.disabled():
            print(f"  {name}: {report['Execution Time']} ms; shared hits {plan['Shared Hit Blocks']}, "
                  f"reads {plan['Shared Read Blocks']}; concurrent n={len(times)}, "
                  f"p50 {median(times):.2f} ms, p95 {times[ceil(len(times)*.95)-1]:.2f} ms, max {times[-1]:.2f} ms")


def test_mixed_admin_workload(db, client, bearer_accounts, workspace_corpus, capsys, monkeypatch):
    from app import db as database
    from app.main import app
    from app.repositories import admin_overview, profiles
    from app.services import rag
    from tests.browser_providers import BrowserProvider

    (admin_id, admin), (customer_id, customer) = bearer_accounts
    pool = app.state.db
    assert pool.max_size >= 8
    samples = defaultdict(list)

    def observe(module, attribute, label):
        original = getattr(module, attribute)

        async def timed(*args, **kwargs):
            started = monotonic()
            try:
                return await original(*args, **kwargs)
            finally:
                samples[label].append((monotonic() - started) * 1000)

        monkeypatch.setattr(module, attribute, timed)

    original_checkout = database._record_checkout

    def checkout(seconds):
        original_checkout(seconds)
        samples["checkout"].append(seconds * 1000)

    monkeypatch.setattr(database, "_record_checkout", checkout)
    monkeypatch.setitem(app.dependency_overrides, rag.get_query_embedding_provider, BrowserProvider)
    monkeypatch.setitem(app.dependency_overrides, rag.get_generation_provider, BrowserProvider)
    observe(profiles, "is_active_account", "active-account lookup")
    observe(admin_overview, "snapshot", "overview SQL")
    observe(repository, "document_list", "document SQL")
    observe(repository, "ai_operations", "AI operations SQL")

    tag = uuid4().hex
    target_subjects = (f"Account login question {tag}", f"Store hours inquiry {tag}")
    targets = [db.execute(
        "insert into public.tickets(customer_id,subject) values(%s,%s) returning id", (customer_id, target_subjects[i]),
    ).fetchone()[0] for i in range(2)]
    create_subjects = iter((
        f"Gift card balance {tag}",
        f"Loyalty points question {tag}",
        f"Shipping delay update {tag}",
        f"Billing invoice copy {tag}",
        f"Warranty coverage details {tag}",
        f"Promo code problem {tag}",
    ))
    projections = [
        ("overview", "GET", "/admin/overview", admin, None, 200),
        ("documents", "GET", "/admin/documents", admin, None, 200),
        ("AI operations", "GET", "/admin/ai-operations", admin, None, 200),
    ]

    def invoke(case):
        label, method, url, headers, payload, status = case
        started = monotonic()
        response = client.request(method, url, headers=headers, json=payload)
        samples[label].append((monotonic() - started) * 1000)
        assert response.status_code == status, (label, response.status_code)

    def stats(values):
        return {"p50": round(median(values), 2), "p95": round(sorted(values)[ceil(len(values)*.95)-1], 2),
                "max": round(max(values), 2), "n": len(values)}

    def run(label, cases, concurrency):
        samples.clear()
        started = monotonic()
        prior = pool.get_stats()
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            list(executor.map(invoke, cases, timeout=30))
        elapsed = monotonic() - started
        assert elapsed < 30
        summary = {name: stats(values) for name, values in samples.items()}
        after = pool.get_stats()
        counters = {name: after.get(name, 0) - prior.get(name, 0) for name in ("requests_errors", "requests_queued")}
        with capsys.disabled():
            print(f"\nPhase 16 {label}, ms: {summary}; pool counters {counters}; "
                  f"{len(cases) / elapsed:.2f} requests/s over {elapsed:.3f} s")
        assert counters["requests_errors"] == 0
        return summary

    def commerce(target):
        return [
            ("orders", "GET", "/orders", customer, None, 200),
            ("tickets", "GET", "/tickets", customer, None, 200),
        ] * 12 + [
            ("create ticket", "POST", "/tickets", customer,
             {"subject": next(create_subjects), "client_request_id": str(uuid4())}, 201)
            for _ in range(2)
        ] + [
            ("admin priority", "PATCH", f"/tickets/{target}", admin, {"priority": "urgent"}, 200),
            ("RAG", "POST", "/rag/query", customer, {"query": "What is the return policy?"}, 200),
        ]

    try:
        # Fixed workloads; eight workers under capacity. A customer read p95 rise
        # above both 2x and +25 ms is material, and is reported separately.
        for case in projections + commerce(targets[0])[:2]:
            invoke(case)
        baseline = run("commerce baseline (28 requests)", commerce(targets[0]), 4)
        run("projection baseline (36 requests)", projections * 12, 4)
        business = commerce(targets[1])
        mixed_cases = [case for index, case in enumerate(projections * 12)
                       for case in business[index:index+1] + [case]]
        joint = run("combined (64 requests)", mixed_cases, 8)
        with capsys.disabled():
            for kind in ("orders", "tickets"):
                old, new = baseline[kind]["p95"], joint[kind]["p95"]
                print(f"Phase 16 {kind} p95 delta: {new-old:.2f} ms; material={new > max(old * 2, old + 25)}")

        assert db.execute("select count(*),count(distinct id) from public.tickets where subject like %s", (f"%{tag}",)).fetchone() == (6, 6)
        assert db.execute("select count(*) from public.tickets where id=any(%s) and priority='urgent'", (targets,)).fetchone() == (2,)

        ready, release = Event(), Event()

        async def occupy_pool():
            loans = []
            try:
                for _ in range(pool.max_size):
                    loans.append(await pool.getconn(timeout=2))
                ready.set()
                with anyio.fail_after(3):
                    await anyio.to_thread.run_sync(release.wait, 2)
            finally:
                for connection in loans:
                    await pool.putconn(connection)

        saturation = client.portal.start_task_soon(occupy_pool)
        try:
            assert ready.wait(4)
            before = pool.get_stats()
            blocked = client.get(f"/tickets/{targets[0]}/processing", headers=customer)
            assert blocked.status_code == 503
            assert blocked.json() == {"detail": "Database temporarily unavailable"}
            assert pool.get_stats()["requests_errors"] == before.get("requests_errors", 0) + 1
        finally:
            release.set()
            saturation.result(timeout=5)
        assert client.get("/orders", headers=customer).status_code == 200
        assert client.get("/admin/overview", headers=customer).status_code == 403
        with capsys.disabled():
            print("Phase 16 saturation: one sanitized 503; checkout and customer reads recovered; 4 creates and 2 priority writes verified.")
    finally:
        db.execute("delete from public.audit_logs where actor_id=any(%s::uuid[])", ([admin_id, customer_id],))
        db.execute("delete from public.tickets where subject like %s", (f"%{tag}",))
