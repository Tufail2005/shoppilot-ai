"""Run the exact Phase 12 web and API behind one guarded disposable ingress."""

import inspect
import io
import json
import os
from contextlib import ExitStack, contextmanager
from decimal import Decimal
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from tests.conftest import ADMIN_DATABASE_URL, _require_isolated_stack
from tests.run_phase8_browser import GRAPH_VERSION_KEY, WEB, _parse_sse, free_port, server, wait_for
from tests.security_support import TEMP_PASSWORD, create_user, user_headers
from tests.test_phase_12_financial_facts import (
    complete_refund, confirm_refund, enqueue_refund_ticket, refund_claim, seed_current_order,
)
from tests.test_phase_13_live import human_followup

BASELINE = "c42ec0a25f548700dbd6f4e2b3d8dcf0ada22a60"
PHASE13 = "4dc6c33306c0ee3f2d141e69daf5adf4a92005fb"
PHASE15 = "4c1b3c6ba805118c6c207bc8158a0b91782c27bb"
PHASE16 = "68c86b51e87529bf64b159511cbd4de7083a5a64"


def rollback_ingress(app, phase):
    import re
    from starlette.responses import JSONResponse

    async def ingress(scope, receive, send):
        if scope["type"] == "http":
            method, path = scope["method"], scope["path"]
            allowed = method in ("GET", "HEAD", "OPTIONS") or (
                method == "POST" and (path == "/tickets" or
                                      re.fullmatch(r"/conversations/[0-9a-fA-F-]{36}/messages", path))
            )
            if not allowed:
                await JSONResponse(
                    {"detail": f"Operation disabled during Phase {phase} rollback."},
                    status_code=403, headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
                return
        await app(scope, receive, send)

    return ingress


@contextmanager
def old_api(path, port, env, phase):
    source = inspect.getsource(rollback_ingress)
    command = f"""
import asyncio, os, uvicorn
from pathlib import Path
import app.main as historical
from app.services.embeddings import get_embedding_provider
from tests.run_phase8_browser import app, rag, Providers, _StubEmbedding
assert Path(historical.__file__).is_relative_to(Path.cwd())
app.dependency_overrides[rag.get_query_embedding_provider] = _StubEmbedding
app.dependency_overrides[rag.get_generation_provider] = Providers
app.dependency_overrides[get_embedding_provider] = _StubEmbedding
for middleware in app.user_middleware:
    if 'allow_origins' in middleware.kwargs:
        middleware.kwargs['allow_origins'] = [os.environ['E2E_BASE_URL']]
{source}
target = app if {phase!r} is None else rollback_ingress(app, {phase!r})
api = uvicorn.Server(uvicorn.Config(target, host='127.0.0.1', port={port}, log_level='warning', proxy_headers=False))
asyncio.run(api.serve(), loop_factory=asyncio.SelectorEventLoop)
"""
    # Prior rollback lanes filter ingress. Phase 16 exercises exact legacy behavior on loopback only.
    with server(["uv", "run", "--frozen", "--offline", "python", "-B", "-c", command],
                cwd=path, env=env) as process:
        wait_for(f"http://localhost:{port}/health/db", process)
        yield


def build_web(path, env):
    cli = ["node", "node_modules/next/dist/bin/next"]
    subprocess.run([*cli, "build"], cwd=path, env=env, check=True)
    return cli


@contextmanager
def web(path, cli, port, env):
    with server([*cli, "start", "--hostname", "127.0.0.1", "--port", str(port)], cwd=path, env=env) as process:
        wait_for(f"http://localhost:{port}/login", process)
        yield


def verify_rollback(*, phase14=False, phase16=False, phase17=False):
    _require_isolated_stack()
    root = WEB.parents[1]
    api_port, web_port = free_port(), free_port()
    assert api_port != web_port
    api_url, web_url = f"http://localhost:{api_port}", f"http://localhost:{web_port}"
    api_env = {key: value for key, value in os.environ.items() if key not in (
        "TICKET_DEPLOYMENT_DATABASE_URL", "TICKET_WORKER_DATABASE_URL",
    )} | {
        "E2E_BASE_URL": web_url, "GEMINI_API_KEY": "", "TICKET_WORKER_ENABLED": "0",
        "GEMINI_SHARED_BUDGET": "false",
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    supabase = f"http://127.0.0.1:{os.environ['TEST_SUPABASE_HTTP_PORT']}"
    web_env = {key: value for key, value in os.environ.items() if not key.startswith(
        ("E2E_", "TEST_", "GEMINI_", "DATABASE_", "ADMIN_DATABASE_", "SUPABASE_", "TICKET_"),
    )} | {
        "NEXT_PUBLIC_SUPABASE_URL": supabase, "SUPABASE_SERVER_URL": supabase,
        "NEXT_PUBLIC_SUPABASE_ANON_KEY": os.environ["E2E_ANON_KEY"], "NEXT_PUBLIC_API_URL": api_url, "API_URL": api_url,
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    npm = "npm.cmd" if sys.platform == "win32" else "npm"
    baseline = PHASE16 if phase17 else PHASE15 if phase16 else PHASE13 if phase14 else BASELINE
    with tempfile.TemporaryDirectory(prefix="shoppilot_application_rollback_") as folder:
        archive = subprocess.check_output(["git", "archive", baseline, "apps/web", "services/api"], cwd=root)
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(folder, filter="data")
        historical_web = Path(folder) / "apps" / "web"
        historical_api = Path(folder) / "services" / "api"
        subprocess.run([npm, "ci", "--offline", "--no-audit", "--no-fund"], cwd=historical_web, check=True, env=web_env)
        subprocess.run(["uv", "sync", "--frozen", "--offline"], cwd=historical_api, check=True, env=api_env)
        old_cli = build_web(historical_web, web_env)
        new_cli = build_web(WEB, web_env)
        current_api = [sys.executable, "-B", "-m", "tests.run_phase8_browser", "--api", str(api_port)]
        with ExitStack() as apis, ExitStack() as webs, psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as db:
            current = apis.enter_context(server(current_api, env=api_env))
            wait_for(f"{api_url}/health/db", current)
            webs.enter_context(web(WEB, new_cli, web_port, web_env))
            if phase17:
                exercise_phase17(db, apis, webs, current_api, historical_api, historical_web, old_cli, new_cli,
                                 api_port, web_port, api_env, web_env)
            elif phase16:
                exercise_phase16(db, apis, webs, current_api, historical_api, historical_web, old_cli, new_cli,
                                 api_port, web_port, api_env, web_env)
            else:
                exercise(db, apis, webs, current_api, historical_api, historical_web, old_cli, new_cli,
                         api_port, web_port, api_env, web_env, phase14=phase14)


def preserved(before, after):
    for name, value in before.items():
        if isinstance(value, list):
            assert all(row in after[name] for row in value), name
        else:
            assert after[name] == value, name


def exercise_phase17(db, apis, webs, current_api, historical_api, historical_web, old_cli, new_cli,
                     api_port, web_port, api_env, web_env):
    from tests.phase17_upgrade import VERSIONS, state

    url = f"http://localhost:{api_port}"
    actor, customer = create_user(role="admin"), create_user()
    before = state(db)
    assert before["shoppilot_ticket.refund_decisions"]
    with httpx.Client(base_url=url, timeout=10, trust_env=False) as http:
        def analytics(status):
            db.execute("delete from shoppilot_guardrail.request_windows where operation='admin_analytics'")
            response = http.get("/admin/analytics?range=7d", headers=user_headers(actor.access_token))
            assert response.status_code == status, (status, response.status_code)
            return response.json()

        def browser(stage):
            db.execute("delete from shoppilot_guardrail.request_windows where operation='admin_analytics'")
            fixture = {"id": actor.id, "email": actor.email, "password": TEMP_PASSWORD}
            subprocess.run(
                ["node", "node_modules/@playwright/test/cli.js", "test", "phase13-rollback.spec.ts",
                 "-g", "Phase 17", "--output", f"test-results/phase17-{stage}"], cwd=WEB,
                env=web_env | {"E2E_BASE_URL": api_env["E2E_BASE_URL"],
                               "E2E_PHASE17_ROLLBACK": json.dumps(fixture), "E2E_ROLLBACK_PHASE": stage},
                check=True,
            )

        initial = analytics(200)
        assert initial["tickets"]["created"] > 0
        webs.close()
        apis.close()
        apis.enter_context(old_api(historical_api, api_port, api_env, None))
        webs.enter_context(web(historical_web, old_cli, web_port, web_env))
        browser("rollback")
        analytics(404)
        for path in ("/admin/overview", "/admin/ai-operations", "/admin/documents", "/admin/escalations"):
            assert http.get(path, headers=user_headers(actor.access_token)).status_code == 200, path
        db.execute("update auth.users set banned_until=now()+interval '1 day' where id=%s", (customer.id,))
        assert http.get("/me", headers=user_headers(customer.access_token)).status_code == 403
        db.execute("update auth.users set banned_until=null where id=%s", (customer.id,))
        created = http.post("/tickets", headers=user_headers(customer.access_token),
                            json={"subject": "Phase 17 rollback-window ticket",
                                  "client_request_id": str(uuid4())})
        assert created.status_code == 201, created.text
        created = created.json()["id"]
        handoff = http.get(f"/admin/tickets/{created}/handoff-state",
                           headers=user_headers(actor.access_token)).json()
        takeover = http.post(f"/admin/tickets/{created}/takeover",
                             headers=user_headers(actor.access_token),
                             json={"expected_state": handoff["expected_state"],
                                   "client_request_id": str(uuid4())})
        assert takeover.status_code == 200, takeover.text
        assert takeover.json()["invalidated_job"]["status"] == "cancelled"
        # Reports cover completed UTC days, so place the real rollback-window
        # writes in the last completed day; today can never be reported.
        completed = db.execute(
            "select date_trunc('day', statement_timestamp() at time zone 'UTC') "
            "- interval '1 day' + interval '12 hours'"
        ).fetchone()[0]
        db.execute("update public.tickets set created_at=%s, updated_at=%s where id=%s",
                   (completed, completed, created))
        db.execute("update public.audit_logs set created_at=%s where metadata->>'ticket_id'=%s",
                   (completed, str(created)))
        db.execute("update shoppilot_ticket.ticket_operations set created_at=%s where ticket_id=%s",
                   (completed, created))
        preserved(before, state(db))
        version_count = 30 + len(VERSIONS)
        assert db.execute("select count(*) from supabase_migrations.schema_migrations").fetchone() == (version_count,)
        webs.close()
        apis.close()
        process = apis.enter_context(server(current_api, env=api_env))
        wait_for(f"{url}/health/db", process)
        webs.enter_context(web(WEB, new_cli, web_port, web_env))
        reactivated = analytics(200)
        assert reactivated.keys() == initial.keys()
        assert reactivated["tickets"]["created"] == initial["tickets"]["created"] + 1
        assert reactivated["human"]["takeovers"] == initial["human"]["takeovers"] + 1
        assert reactivated["daily"][-1]["tickets_created"] == initial["daily"][-1]["tickets_created"] + 1
        assert reactivated["daily"][-1]["takeovers"] == initial["daily"][-1]["takeovers"] + 1
        for metric in ("attribution", "escalations", "chat"):
            assert reactivated[metric] == initial[metric], metric
        browser("reactivation")
        preserved(before, state(db))
        print(f"Exact Phase 16 {PHASE16} rollback and Phase 17 reactivation passed "
              f"with {version_count} migrations, one rollback-window ticket and takeover, "
              "and preserved state.")


def exercise_phase16(db, apis, webs, current_api, historical_api, historical_web, old_cli, new_cli,
                     api_port, web_port, api_env, web_env):
    from tests.prepare_phase610_stack import phase16_snapshot
    from tests.test_documents_units import _build_pdf
    from tests.test_phase_13_escalation_review import Fixtures

    url = f"http://localhost:{api_port}"
    actor, customer = create_user(role="admin"), create_user()
    admin, user = user_headers(actor.access_token), user_headers(customer.access_token)
    with httpx.Client(base_url=url, timeout=20, trust_env=False) as http:
        def request(method, path, headers=admin, status=200, **kwargs):
            response = http.request(method, path, headers=headers, **kwargs)
            assert response.status_code == status, (method, path, response.status_code)
            return response

        def browser(stage):
            fixture = {"id": actor.id, "email": actor.email, "password": TEMP_PASSWORD}
            subprocess.run(["node", "node_modules/@playwright/test/cli.js", "test", "phase13-rollback.spec.ts",
                            "-g", "Phase 16", "--output", f"test-results/phase16-{stage}"],
                           cwd=WEB, env=web_env | {"E2E_BASE_URL": api_env["E2E_BASE_URL"],
                           "E2E_PHASE16_ROLLBACK": json.dumps(fixture), "E2E_ROLLBACK_PHASE": stage}, check=True)

        request("GET", "/admin/overview")
        assert db.execute("select shoppilot_ticket.synthetic_enabled()").fetchone() == (False,)
        before = phase16_snapshot(db)
        assert before["shoppilot_ticket.refund_decisions"]
        fixture = Fixtures(db)
        review_ticket = fixture.ticket()
        escalation = fixture.escalation(review_ticket, fixture.job(review_ticket))
        order = db.execute("insert into public.orders(customer_id,status,total) values(%s,'delivered',123) returning id",
                           (customer.id,)).fetchone()[0]
        webs.close()
        apis.close()
        apis.enter_context(old_api(historical_api, api_port, api_env, None))
        webs.enter_context(web(historical_web, old_cli, web_port, web_env))
        browser("rollback")
        request("GET", "/admin/overview", status=404)
        assert request("GET", "/me", user).json()["id"] == customer.id
        assert request("GET", f"/orders/{order}", user).json()["id"] == str(order)
        db.execute("update auth.users set banned_until=now()+interval '1 day' where id=%s", (customer.id,))
        request("GET", "/me", user)
        request("GET", "/orders", user)
        print("Exact Phase 15 accepted an already-issued banned bearer on /me and /orders; traffic isolation is required.")
        db.execute("update auth.users set banned_until=null where id=%s", (customer.id,))

        created = request("POST", "/tickets", user, 201, json={"subject": "Exact Phase 15 rollback ticket",
                          "client_request_id": str(uuid4())}).json()["id"]
        path = f"/admin/tickets/{created}"
        state = request("GET", f"{path}/handoff-state").json()
        take = {"expected_state": state["expected_state"], "client_request_id": str(uuid4())}
        assert request("POST", f"{path}/takeover", json=take).json()["invalidated_job"]["status"] == "cancelled"
        review = request("GET", f"/admin/escalations/{escalation}").json()
        reject = {"expected_fingerprint": review["proposal"]["fingerprint"],
                  "client_request_id": str(uuid4()), "reason": "Synthetic nonfinancial review"}
        decision_path = f"/admin/escalations/{escalation}/reject"
        assert request("POST", decision_path, json=reject).json()["outcome"] == "rejected"
        assert request("POST", decision_path, json=reject).json()["replayed"]

        upload = request("POST", "/admin/documents", status=201, data={"visibility": "internal"}, files={
            "file": ("rollback-synthetic.pdf", _build_pdf(["Synthetic rollback verification evidence."]), "application/pdf"),
        }).json()
        assert upload["status"] == "ready"
        document_path = f"/admin/documents/{upload['id']}"
        request("PATCH", document_path, json={"visibility": "public"})
        request("DELETE", document_path, status=204)
        assert db.execute("select count(*) from storage.objects where bucket_id='documents'").fetchone() == (0,)
        db.execute("insert into shoppilot_guardrail.provider_budget(quota_group,model,rpm,tpm,max_active) "
                   "values ('embedding','rollback-offline',1,1000,1)")
        with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as api:
            command = "select shoppilot_guardrail.acquire_provider('embedding','rollback-offline',1)"
            permit = api.execute(command).fetchone()[0]["permit"]
            assert api.execute(command).fetchone()[0]["retry_after"] > 0
            api.execute("select shoppilot_guardrail.settle_provider('embedding',%s,1,0)", (permit,))
        after = phase16_snapshot(db)
        for name, original in before.items():
            if isinstance(original, list):
                assert all(row in after[name] for row in original), name
            else:
                assert after[name] == original, name
        print(f"Exact Phase 15 {PHASE15}: web/API compatibility, receipt replay and untouched business rows verified.")

        webs.close()
        apis.close()
        process = apis.enter_context(server(current_api, env=api_env))
        wait_for(f"{url}/health/db", process)
        webs.enter_context(web(WEB, new_cli, web_port, web_env))
        db.execute("update auth.users set banned_until=now()+interval '1 day' where id=%s", (customer.id,))
        request("GET", "/me", user, 403)
        request("GET", "/orders", user, 403)
        db.execute("update auth.users set banned_until=null where id=%s", (customer.id,))
        for route in ("/admin/overview", "/admin/documents", "/admin/ai-operations"):
            assert request("GET", route).headers["cache-control"] == "private, no-store"
        assert request("POST", f"{path}/takeover", json=take).json()["replayed"]
        assert request("POST", decision_path, json=reject).json()["replayed"]
        assert db.execute("select count(*) from supabase_migrations.schema_migrations").fetchone() == (30,)
        browser("reactivation")
        assert phase16_snapshot(db) == after
        print("Phase 16 reactivated with current authorization, all workspace reads and historical receipts; untouched state preserved.")


def exercise(db, apis, webs, current_api, historical_api, historical_web, old_cli, new_cli,
             api_port, web_port, api_env, web_env, *, phase14=False):
    api_url = f"http://localhost:{api_port}"
    customer, admin = create_user(), create_user(role="admin")
    customer_headers = user_headers(customer.access_token)
    admin_headers = user_headers(admin.access_token)
    worker_password = uuid4().hex
    db.execute(sql.SQL("alter role shoppilot_ticket_worker password {}").format(sql.Literal(worker_password)))
    dsn = make_conninfo(ADMIN_DATABASE_URL, user="shoppilot_ticket_worker", password=worker_password)

    def request(method, path, *, headers=customer_headers, code=200, body=None):
        response = httpx.request(method, api_url + path, headers=headers, json=body, timeout=20, trust_env=False)
        assert response.status_code == code, (method, path, response.status_code, response.text[:300])
        return response

    def handoff(ticket, operation, fields, *, code=200):
        path = f"/admin/tickets/{ticket}"
        state = request("GET", f"{path}/handoff-state", headers=admin_headers).json()
        payload = {"expected_state": state["expected_state"], "client_request_id": str(uuid4()), **fields}
        return request("POST", f"{path}/{operation}", headers=admin_headers, code=code, body=payload).json(), payload

    def decide(escalation, action, **fields):
        base = f"/admin/escalations/{escalation}"
        review = request("GET", base, headers=admin_headers).json()
        payload = {"expected_fingerprint": review["proposal"]["fingerprint"], "client_request_id": str(uuid4()), **fields}
        return request("POST", f"{base}/{action}", headers=admin_headers, body=payload).json(), payload

    def finance_case(order, dsn):
        ticket = enqueue_refund_ticket(
            db, order, "I request a full refund for my linked order", customer_id=customer.id,
        )
        with psycopg.connect(dsn, autocommit=True) as worker:
            prompt = complete_refund(worker, refund_claim(worker))
            assert prompt["status"] == "waiting_customer"
            confirm_refund(db, ticket, prompt["message_id"], customer_id=customer.id)
            result = complete_refund(worker, refund_claim(worker))
        return ticket, result

    order, product, policy, _ = seed_current_order(db, "50.01", customer_id=customer.id)
    _, pending = finance_case(order, dsn)
    approved, approval_payload = decide(pending["escalation_id"], "approve")
    assert approved["refund"]["reserved_amount"] == "50.01"
    other_order, _, _, _ = seed_current_order(
        db, "50.00", customer_id=customer.id, shared_policy_and_product=(policy, product),
    )
    _, fulfillment = finance_case(other_order, dsn)
    acknowledged, _ = decide(fulfillment["escalation_id"], "acknowledge")
    assert acknowledged["refund"]["reserved_amount"] == "50.00"
    rejected_ticket = request("POST", "/tickets", code=201, body={"subject": "A missing item"}).json()["id"]
    with psycopg.connect(dsn, autocommit=True) as worker:
        job = worker.execute("select shoppilot_ticket.claim(%s)", (uuid4(),)).fetchone()[0]
        assert db.execute("select ticket_id::text from shoppilot_ticket.jobs where id=%s", (job["id"],)).fetchone() == (rejected_ticket,)
        assert worker.execute("select shoppilot_ticket.start(%s,%s)", (job["id"], job["token"])).fetchone()[0]
        review = worker.execute("select shoppilot_ticket.complete(%s,%s,%s)",
                                (job["id"], job["token"], Jsonb({"route": "missing"}))).fetchone()[0]
    rejected, _ = decide(review["escalation_id"], "reject", reason="The requested remedy is unsupported.")
    assert rejected["outcome"] == "rejected" and rejected["refund"] is None

    create = {"subject": "Rollback retained human ticket", "client_request_id": str(uuid4())}
    owned = request("POST", "/tickets", code=201, body=create).json()["id"]
    with psycopg.connect(dsn, autocommit=True) as worker:
        claim = worker.execute("select shoppilot_ticket.claim(%s)", (uuid4(),)).fetchone()[0]
        assert worker.execute("select shoppilot_ticket.start(%s,%s)", (claim["id"], claim["token"])).fetchone()[0]
        taken, takeover_payload = handoff(owned, "takeover", {})
        assert taken["invalidated_job"]["id"] == claim["id"]
        assert worker.execute("select shoppilot_ticket.complete(%s,%s,%s)", (
            claim["id"], claim["token"], Jsonb({"route": "missing"}),
        )).fetchone() == (None,)
    handoff(owned, "messages", {"visibility": "internal", "content": "Rollback private note"}, code=201)
    prompt, _ = handoff(owned, "messages", {
        "visibility": "customer", "content": "Rollback retained clarification", "request_reply": True,
    }, code=201)
    returning = request("POST", "/tickets", code=201, body={"subject": "Check this order", "order_id": str(order)}).json()["id"]
    handoff(returning, "takeover", {})
    input_id = human_followup(db, returning, admin.id, customer.id, "Please check the delivery status.")
    returned, return_payload = handoff(returning, "return-to-ai", {"input_message_id": input_id, "reason_code": "customer_followup"})
    assert returned["job"]["work_scope"] == "nonfinancial"

    conversation = uuid4()
    chat_body = {"message": "Show me my orders.", "client_message_id": str(uuid4())}
    chat_path = f"/conversations/{conversation}/messages"

    def chat(payload):
        reply = request("POST", chat_path, body=payload)
        assert reply.headers["content-type"].startswith("text/event-stream")
        assert reply.headers["cache-control"] == "no-cache, no-transform"
        assert "event: done" in reply.text
        return dict(_parse_sse(reply.text))["assistant_message"]["id"]

    first_response = chat(chat_body)
    thread = db.execute(
        "select thread_id from shoppilot_checkpoint.threads where conversation_id=%s", (conversation,),
    ).fetchone()[0]

    def checkpoints():
        return db.execute(
            "select checkpoint_ns,checkpoint_id from shoppilot_checkpoint.checkpoints "
            "where thread_id=%s and metadata->>%s='2'", (thread, GRAPH_VERSION_KEY),
        ).fetchall()

    checkpoints_before = checkpoints()
    assert checkpoints_before
    durable = ("jobs", "ticket_operations", "escalation_decisions", "refund_decisions")

    def snapshot():
        rows = {table: db.execute(sql.SQL("select to_jsonb(t) from {} t order by id").format(
            sql.Identifier("shoppilot_ticket", table),
        )).fetchall() for table in durable}
        for table, key in (("tickets", "id"), ("ticket_messages", "ticket_id"), ("escalations", "ticket_id")):
            rows[table] = db.execute(sql.SQL(
                "select to_jsonb(t) from {} t where {} in (select id from public.tickets where customer_id=%s) order by id"
            ).format(sql.Identifier("public", table), sql.Identifier(key)), (customer.id,)).fetchall()
        if phase14:
            for schema, table in (("public", "audit_logs"), ("shoppilot_guardrail", "request_windows"),
                                  ("shoppilot_guardrail", "provider_budget")):
                rows[table] = db.execute(sql.SQL("select to_jsonb(t)::text from {} t order by 1").format(
                    sql.Identifier(schema, table),
                )).fetchall()
        return rows

    # Stop claims (no worker is running), fence the known stale token and disable
    # the gate through its owner path before the historical API can accept traffic.
    assert db.execute("select count(*) from shoppilot_ticket.jobs where status='running'").fetchone() == (0,)
    db.execute("delete from shoppilot_ticket.synthetic_activation where singleton")
    assert db.execute("select shoppilot_ticket.synthetic_enabled()").fetchone() == (False,)
    if phase14:
        assert db.execute("select count(*) from shoppilot_guardrail.provider_permits").fetchone() == (0,)
        db.execute(
            "insert into shoppilot_guardrail.provider_budget(quota_group,model,rpm,tpm,rpd,max_active,requests_day) "
            "values('generation','synthetic rollback',1,1000,2,1,1)"
        )
    before = snapshot()
    browser_env = web_env | {"E2E_BASE_URL": api_env["E2E_BASE_URL"], "E2E_PHASE13_ROLLBACK": json.dumps({
        "customer": {"id": customer.id, "email": customer.email, "password": TEMP_PASSWORD},
        "admin": {"id": admin.id, "email": admin.email, "password": TEMP_PASSWORD},
        "owned": owned, "escalation": pending["escalation_id"],
    })}

    def browser(phase):
        subprocess.run(
            ["node", "node_modules/@playwright/test/cli.js", "test", "phase13-rollback.spec.ts",
             "--output", f"test-results/phase13-{phase}"],
            cwd=WEB, env=browser_env | {"E2E_ROLLBACK_PHASE": phase, "E2E_PHASE14_ROLLBACK": str(int(phase14))}, check=True,
        )

    webs.close()
    webs.enter_context(web(historical_web, old_cli, web_port, web_env))
    apis.close()
    apis.enter_context(old_api(historical_api, api_port, api_env, 13 if phase14 else 12))
    assert request("GET", "/me").json()["id"] == customer.id
    assert request("GET", "/orders").json()["total"] == 2
    assert request("GET", f"/tickets/{owned}").json()["assigned_to_type"] == "admin"
    assert request("GET", chat_path).json()["items"]
    assert chat(chat_body) == first_response
    assert chat({"message": "Thank you", "client_message_id": str(uuid4())}) != first_response
    assert request("POST", "/tickets", code=201, body=create).json()["id"] == owned
    for method, path, headers in [
        ("PATCH", f"/tickets/{owned}", admin_headers),
        ("POST", f"/tickets/{owned}/messages", customer_headers),
        ("POST", f"/tickets/{returning}/messages", customer_headers),
        ("POST", f"/admin/tickets/{owned}/takeover", admin_headers),
    ]:
        assert "disabled during" in request(method, path, headers=headers, code=403, body={}).text
    messages = request("GET", f"/tickets/{owned}/messages").json()["items"]
    assert [message["content"] for message in messages] == ["Rollback retained clarification"]
    browser("rollback")
    assert snapshot() == before
    during_body = {"subject": "Rollback window ticket", "client_request_id": str(uuid4())}
    during = request("POST", "/tickets", code=201, body=during_body).json()["id"]
    assert request("POST", "/tickets", code=201, body=during_body).json()["id"] == during
    assert db.execute("select generation,status,work_scope from shoppilot_ticket.jobs where ticket_id=%s",
                      (during,)).fetchall() == [(1, "queued", "standard")]
    # The chat writer compacts to the v2 head before each send, so the older
    # checkpoints of the captured run may legitimately be removed by the exact
    # Phase 12 writer; the rollback must retain the thread and its v2 head.
    assert max(checkpoints_before) in checkpoints()
    if phase14:
        assert "disabled during" in request("POST", "/rag/query", code=403, body={"query": "Synthetic policy"}).text
    print(f"Exact Phase {13 if phase14 else 12} web and API ({PHASE13 if phase14 else BASELINE}) "
          "retained support records, authenticated, served chat and "
          "created/replayed a ticket with one queued job; the sole ingress blocked unsafe writes.", flush=True)

    apis.close()
    current = apis.enter_context(server(current_api, env=api_env))
    wait_for(f"{api_url}/health/db", current)
    webs.close()
    webs.enter_context(web(WEB, new_cli, web_port, web_env))
    browser("reactivation")
    assert request("GET", "/admin/escalations?status=approved", headers=admin_headers).json()["total"] == 1
    for path, payload in (
        (f"/admin/escalations/{pending['escalation_id']}/approve", approval_payload),
        (f"/admin/tickets/{owned}/takeover", takeover_payload),
        (f"/admin/tickets/{returning}/return-to-ai", return_payload),
    ):
        assert request("POST", path, headers=admin_headers, body=payload).json()["replayed"]
    assert request("GET", f"/tickets/{owned}/processing").json()["human_clarification"]["id"] == prompt["clarification_id"]
    assert request("GET", f"/admin/tickets/{owned}/handoff-state", headers=admin_headers).json()["assignment"]["admin_id"] == admin.id
    assert db.execute("select shoppilot_ticket.schedule_existing(%s,'historical',null,true)", (during,)).fetchone() == (
        "already_active",
    )
    assert db.execute("select reserved_amount,settlement from shoppilot_ticket.refund_decisions order by reserved_amount").fetchall() == [
        (Decimal("50.00"), "not_settled"), (Decimal("50.01"), "not_settled"),
    ]
    with psycopg.connect(dsn, autocommit=True) as worker:
        job = worker.execute("select shoppilot_ticket.claim(%s)", (uuid4(),)).fetchone()[0]
        assert job["id"] == returned["job"]["id"]
        db.execute("update shoppilot_ticket.jobs set lease_expires_at=clock_timestamp()-interval '1 second' where id=%s",
                   (job["id"],))
        assert worker.execute("select shoppilot_ticket.recover_expired(25::smallint)").fetchone() == (1,)
        assert worker.execute("select shoppilot_ticket.complete(%s,%s,%s)",
                              (job["id"], job["token"], Jsonb({"route": "missing"}))).fetchone() == (None,)
    jobs = db.execute(
        "select generation,status,source from shoppilot_ticket.jobs where ticket_id=%s order by generation",
        (returning,),
    ).fetchall()
    assert jobs == [(1, "cancelled", "created"), (2, "queued", "return_to_ai")], jobs
    assert db.execute("select generation,status,work_scope,return_input_id::text from shoppilot_ticket.jobs where id=%s",
                      (returned["job"]["id"],)).fetchone() == (2, "queued", "nonfinancial", input_id)
    assert db.execute("select count(*) from shoppilot_ticket.escalation_decisions").fetchone() == (3,)
    if phase14:
        charged = db.execute(
            "select coalesce(sum(used),0) from shoppilot_guardrail.request_windows where actor=%s", (customer.id,),
        ).fetchone()[0]
        assert chat(chat_body) == first_response
        assert db.execute(
            "select coalesce(sum(used),0) from shoppilot_guardrail.request_windows where actor=%s", (customer.id,),
        ).fetchone()[0] == charged + 1
    print(f"Phase {14 if phase14 else 13} API then web restored; receipts replayed without writes, bindings and reservations survived, "
          "and one restricted generation recovered without duplicate jobs.", flush=True)


if __name__ == "__main__":
    verify_rollback(phase14="--phase14" in sys.argv[1:], phase16="--phase16" in sys.argv[1:],
                    phase17="--phase17" in sys.argv[1:])
