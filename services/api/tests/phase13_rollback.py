"""Rehearse exact application rollbacks on a marked disposable stack."""

import argparse
import inspect
import io
import json
import os
from contextlib import ExitStack, contextmanager
from decimal import Decimal
from pathlib import Path
import shutil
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

from app.repositories.checkpoints import GRAPH_VERSION, GRAPH_VERSION_KEY
from tests.conftest import ADMIN_DATABASE_URL, _require_isolated_stack
from tests.run_phase8_browser import WEB, _parse_sse, free_port, server, wait_for
from tests.security_support import TEMP_PASSWORD, create_user, user_headers
from tests.test_phase_12_financial_facts import (
    complete_refund, confirm_refund, enqueue_refund_ticket, refund_claim, seed_current_order,
)
from tests.test_phase_13_live import human_followup

BASELINE = "c42ec0a25f548700dbd6f4e2b3d8dcf0ada22a60"
PHASE13 = "4dc6c33306c0ee3f2d141e69daf5adf4a92005fb"
PHASE15 = "4c1b3c6ba805118c6c207bc8158a0b91782c27bb"
PHASE18A = "10477eff1fd384e37c10e18e285a5bc68369b547"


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
from tests.conftest import _require_isolated_stack
from app.services.embeddings import get_embedding_provider
from tests.run_phase8_browser import app, rag, Providers, _StubEmbedding
assert Path(historical.__file__).is_relative_to(Path.cwd())
if {phase!r} == '18B':
    from tests.browser_providers import configure
    _require_isolated_stack()
    configure(app)
else:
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
    # Phase 16 alone exercises unfiltered legacy behavior on loopback only.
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


def verify_rollback(*, phase14=False, phase16=False, phase18=False):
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
    if phase18:
        api_env["INGESTION_RECOVERY_ENABLED"] = "false"
    supabase = f"http://127.0.0.1:{os.environ['TEST_SUPABASE_HTTP_PORT']}"
    web_env = {key: value for key, value in os.environ.items() if not key.startswith(
        ("E2E_", "TEST_", "GEMINI_", "DATABASE_", "ADMIN_DATABASE_", "SUPABASE_", "TICKET_"),
    )} | {
        "NEXT_PUBLIC_SUPABASE_URL": supabase, "SUPABASE_SERVER_URL": supabase,
        "NEXT_PUBLIC_SUPABASE_ANON_KEY": os.environ["E2E_ANON_KEY"], "NEXT_PUBLIC_API_URL": api_url, "API_URL": api_url,
        "NEXT_TELEMETRY_DISABLED": "1",
    }
    npm = "npm.cmd" if sys.platform == "win32" else "npm"
    baseline = PHASE18A if phase18 else PHASE15 if phase16 else PHASE13 if phase14 else BASELINE
    with tempfile.TemporaryDirectory(prefix="shoppilot_application_rollback_") as folder:
        archive = subprocess.check_output(["git", "archive", baseline, "apps/web", "services/api"], cwd=root)
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(folder, filter="data")
        historical_web = Path(folder) / "apps" / "web"
        historical_api = Path(folder) / "services" / "api"
        subprocess.run([npm, "ci", "--offline", "--no-audit", "--no-fund"], cwd=historical_web, check=True, env=web_env)
        subprocess.run(["uv", "sync", "--frozen", "--offline"], cwd=historical_api, check=True, env=api_env)
        current_web = WEB
        if phase18:
            # A release rehearsal must not overwrite another verification run's .next build.
            current_web = Path(folder) / "current-web"
            shutil.copytree(WEB, current_web, ignore=shutil.ignore_patterns(
                ".next", "node_modules", ".env*", "playwright-report", "test-results", "*.tsbuildinfo",
            ))
            subprocess.run([npm, "ci", "--offline", "--no-audit", "--no-fund"],
                           cwd=current_web, check=True, env=web_env)
        old_cli = build_web(historical_web, web_env)
        new_cli = build_web(current_web, web_env)
        current_api = [sys.executable, "-B", "-m", "tests.run_phase8_browser", "--api", str(api_port)]
        with ExitStack() as apis, ExitStack() as webs, psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as db:
            current = apis.enter_context(server(current_api, env=api_env))
            wait_for(f"{api_url}/health/db", current)
            webs.enter_context(web(current_web, new_cli, web_port, web_env))
            if phase18:
                exercise_phase18(db, apis, webs, current_api, historical_api, historical_web, current_web, old_cli, new_cli,
                                 api_port, web_port, api_env, web_env)
            elif phase16:
                exercise_phase16(db, apis, webs, current_api, historical_api, historical_web, old_cli, new_cli,
                                 api_port, web_port, api_env, web_env)
            else:
                exercise(db, apis, webs, current_api, historical_api, historical_web, old_cli, new_cli,
                         api_port, web_port, api_env, web_env, phase14=phase14)


def exercise_phase18(db, apis, webs, current_api, historical_api, historical_web, current_web, old_cli, new_cli,
                     api_port, web_port, api_env, web_env):
    from tests.prepare_phase610_stack import check_phase18_catalog, phase18_catalog_snapshot, phase18_records
    from tests.test_phase_13_escalation_review import Fixtures

    check_phase18_catalog(db)
    actor, customer = create_user(role="admin"), create_user()
    db.execute("update public.profiles set full_name='Phase 18 rollback customer' where id=%s", (customer.id,))
    admin, user = user_headers(actor.access_token), user_headers(customer.access_token)
    url = f"http://localhost:{api_port}"
    with httpx.Client(base_url=url, timeout=20, trust_env=False) as http:
        def request(method, path, headers=user, status=200, **kwargs):
            response = http.request(method, path, headers=headers, **kwargs)
            assert response.status_code == status, (method, path, response.status_code)
            return response

        order = db.execute("insert into public.orders(customer_id,status,total) values(%s,'delivered',123) returning id",
                           (customer.id,)).fetchone()[0]
        db.execute("insert into public.order_items(order_id,product_id,quantity,price) "
                   "select %s,id,1,123 from public.products order by id limit 1", (order,))
        create = {"subject": "Phase 18 rollback clarification", "order_id": str(order), "client_request_id": str(uuid4())}
        ticket = request("POST", "/tickets", status=201, json=create).json()["id"]
        handoff = f"/admin/tickets/{ticket}"

        def handoff_body():
            state = request("GET", f"{handoff}/handoff-state", admin).json()
            return {"expected_state": state["expected_state"], "client_request_id": str(uuid4())}

        take = handoff_body()
        assert request("POST", f"{handoff}/takeover", admin, json=take).json()["invalidated_job"]["status"] == "cancelled"
        request("POST", f"{handoff}/messages", admin, 201, json={
            **handoff_body(), "visibility": "internal", "content": "Phase 18 rollback private note",
        })
        clarification = request("POST", f"{handoff}/messages", admin, 201, json={
            **handoff_body(), "visibility": "customer", "content": "Phase 18 rollback question", "request_reply": True,
        }).json()["clarification_id"]
        fixtures = Fixtures(db)
        review_ticket = fixtures.ticket()
        escalation = fixtures.escalation(review_ticket, fixtures.job(review_ticket))
        review_path = f"/admin/escalations/{escalation}"
        review = request("GET", review_path, admin).json()
        reject = {"expected_fingerprint": review["proposal"]["fingerprint"], "client_request_id": str(uuid4()),
                  "reason": "Synthetic rollback decision"}
        assert request("POST", f"{review_path}/reject", admin, json=reject).json()["outcome"] == "rejected"
        chat_path = f"/conversations/{uuid4()}/messages"
        send = {"message": "Show me my orders.", "client_message_id": str(uuid4())}

        def chat():
            response = request("POST", chat_path, json=send)
            assert response.headers["content-type"].startswith("text/event-stream")
            assert "event: done" in response.text
            return dict(_parse_sse(response.text))["assistant_message"]["id"]

        assistant = chat()

        def read():
            assert request("GET", "/me").json()["id"] == customer.id
            assert request("GET", f"/orders/{order}").json()["items"][0]["price"] == "123.00"
            orders = request("GET", "/orders", admin, params={
                "order_id": str(order), "include_item_summary": "true", "include_customer_label": "true",
            }).json()
            assert orders["total"] == 1 and orders["items"][0]["item_summary"]["line_count"] == 1
            assert orders["items"][0]["customer_label"] == {"display_name": "Phase 18 rollback customer"}
            request("GET", f"/orders/{order}", status=403, params={"include_customer_label": "true"})
            assert request("GET", f"/tickets/{ticket}", admin, params={"include_customer_label": "true"}).json()[
                "customer_label"
            ] == {"display_name": "Phase 18 rollback customer"}
            messages = request("GET", f"/tickets/{ticket}/messages").json()["items"]
            assert [msg["content"] for msg in messages] == ["Phase 18 rollback question"]
            assert request("GET", f"/tickets/{ticket}/processing").json()["human_clarification"]["id"] == clarification
            login = http.get(f"{api_env['E2E_BASE_URL']}/login")
            assert login.status_code == 200 and "Sign in to your ShopPilot account." in login.text

        read()
        assert db.execute("select shoppilot_ticket.synthetic_enabled()").fetchone() == (False,)
        assert db.execute("select count(*) from shoppilot_ticket.jobs where status='running'").fetchone() == (0,)
        before = phase18_records(db, rollback=True)
        catalog = phase18_catalog_snapshot(db)
        for table in ("public.messages", "public.ticket_messages", "public.audit_logs",
                      "shoppilot_ticket.ticket_operations", "shoppilot_ticket.escalation_decisions",
                      "shoppilot_ticket.refund_decisions", "shoppilot_checkpoint.checkpoints"):
            assert before[table], table
        assert not before["shoppilot_guardrail.provider_permits"]
        assert not before["shoppilot_guardrail.request_leases"]
        assert db.execute("select reserved_amount,settlement from shoppilot_ticket.refund_decisions").fetchall() == [
            (Decimal("100.00"), "not_settled"),
        ]

        # Switch the only listeners; never run current and historical writers together.
        webs.close()
        apis.close()
        apis.enter_context(old_api(historical_api, api_port, api_env, "18B"))
        webs.enter_context(web(historical_web, old_cli, web_port, web_env))
        read()
        assert chat() == assistant
        assert request("POST", "/tickets", status=201, json=create).json()["id"] == ticket
        assert db.execute(
            "select count(*) from public.tool_runs where tool_name='create_ticket' "
            "and result->>'outcome'='replayed'",
        ).fetchone() == (1,)
        for method, path, headers in (
            ("PATCH", f"/tickets/{ticket}", admin),
            ("POST", f"/tickets/{ticket}/messages", user),
            ("POST", f"{handoff}/takeover", admin),
            ("POST", f"{review_path}/reject", admin),
            ("POST", "/rag/query", admin),
            ("POST", "/admin/documents", admin),
            ("DELETE", f"/admin/documents/{uuid4()}", admin),
        ):
            response = request(method, path, headers, 403, json={})
            assert response.json() == {"detail": "Operation disabled during Phase 18B rollback."}
            assert response.headers["cache-control"] == "no-store"
        replay = phase18_records(db, rollback=True)
        assert replay == before, {name: (set(before[name]), set(replay[name])) for name in before if replay[name] != before[name]}
        assert phase18_catalog_snapshot(db) == catalog
        during_body = {"subject": "Phase 18 rollback window ticket", "client_request_id": str(uuid4())}
        during = request("POST", "/tickets", status=201, json=during_body).json()["id"]
        assert request("POST", "/tickets", status=201, json=during_body).json()["id"] == during
        assert db.execute(
            "select generation,status,work_scope from shoppilot_ticket.jobs where ticket_id=%s", (during,),
        ).fetchall() == [(1, "queued", "standard")]
        after = phase18_records(db, rollback=True)
        for table, rows in before.items():
            if table in ("public.tickets", "shoppilot_ticket.jobs", "public.audit_logs"):
                added = set(after[table]) - set(rows)
                assert len(added) == 1 and set(rows) < set(after[table]), table
                key = "id" if table == "public.tickets" else "ticket_id"
                record = json.loads(added.pop())
                if table == "public.audit_logs":
                    assert record["action"] == "ticket.created"
                actual = record["metadata"][key] if table == "public.audit_logs" else record[key]
                assert actual == during, table
            elif table == "public.tool_runs":
                # The one new ticket writes its own create_ticket run; no other tool run may appear.
                added = set(after[table]) - set(rows)
                assert len(added) == 1 and set(rows) < set(after[table]) and all(
                    json.loads(record)["tool_name"] == "create_ticket" for record in added
                ), table
            else:
                assert rows == after[table], table
        print(f"Exact Phase 18A {PHASE18A} served web/API on loopback only; "
              "guarded rollback preserved authoritative records and queued one new ticket exactly once.")

        webs.close()
        apis.close()
        current = apis.enter_context(server(current_api, env=api_env))
        wait_for(f"{url}/health/db", current)
        webs.enter_context(web(current_web, new_cli, web_port, web_env))
        read()
        assert chat() == assistant
        assert request("POST", f"{handoff}/takeover", admin, json=take).json()["replayed"]
        assert request("POST", f"{review_path}/reject", admin, json=reject).json()["replayed"]
        assert request("POST", "/tickets", status=201, json=during_body).json()["id"] == during
        check_phase18_catalog(db)
        assert phase18_catalog_snapshot(db) == catalog
        assert phase18_records(db, rollback=True) == after
        print("Current API then web reactivated; receipts replayed and all authoritative rows, "
              "31 migrations and exact catalog/RLS/ACL boundaries survived.")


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

    def checkpoints(version):
        return db.execute(
            "select checkpoint_ns,checkpoint_id from shoppilot_checkpoint.checkpoints "
            "where thread_id=%s and metadata->>%s=%s", (thread, GRAPH_VERSION_KEY, str(version)),
        ).fetchall()

    checkpoints_before = checkpoints(GRAPH_VERSION)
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
    # The historical writer must keep the thread and write genuine v2 snapshots.
    # A head from a newer graph version is reset; the transcript was replayed above.
    historical_checkpoints = checkpoints(2)
    assert historical_checkpoints
    if GRAPH_VERSION == 2:
        assert max(checkpoints_before) in historical_checkpoints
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
    parser = argparse.ArgumentParser(description=__doc__)
    phase = parser.add_mutually_exclusive_group()
    for name in ("--phase14", "--phase16", "--phase18"):
        phase.add_argument(name, action="store_true")
    verify_rollback(**vars(parser.parse_args()))
