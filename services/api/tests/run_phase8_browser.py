"""Run Playwright and the web/API servers against the marked disposable stack."""

import argparse
import asyncio
from contextlib import contextmanager
from decimal import Decimal
from getpass import getpass
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlsplit
import uuid

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg_pool import AsyncConnectionPool
import uvicorn

from tests.conftest import ADMIN_DATABASE_URL, _require_isolated_stack, assert_empty_rag_corpus
from tests.security_support import TEMP_PASSWORD, create_user, delete_user, user_headers
from tests.test_phase_7_chat_integration import _StubEmbedding, _parse_sse
from tests.test_phase_9_memory import Providers, seed_pairs
from app.core.rollback_chat_checkpoints import purge
from app.repositories.checkpoints import GRAPH_VERSION_KEY
from app.main import app
from app.services import rag


WEB = Path(__file__).resolve().parents[3] / "apps" / "web"
PHASE_8_BASELINE = "81ea40ba0001503c0d543825209821fe06b53f98"
PHASE_9_BASELINE = "7a1a3c52104959cdd5ae729816f756410e0bfd7d"
PHASE_10_BASELINE = "9280c8b518219ce0f76ccada439fe8543f18f9dc"
TICKET_BROWSER_CASE = "Phase 12 clarification"


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@contextmanager
def server(command, *, cwd=None, env=None):
    # Inherit terminal output; do not print environment or credentials.
    process = subprocess.Popen(command, cwd=cwd, env=env)
    try:
        yield process
    finally:
        if process.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=False)
            else:
                process.terminate()
            process.wait(timeout=20)


def wait_for(url, process, *, timeout=90):
    deadline = time.monotonic() + timeout
    while process.poll() is None and time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=5, trust_env=False)
            if response.is_success or response.is_redirect:
                return
        except httpx.RequestError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Disposable server did not become ready: {url}")


def serve_api(port):
    _require_isolated_stack()
    from tests.browser_providers import configure

    configure(app)
    api = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False))
    asyncio.run(api.serve(), loop_factory=asyncio.SelectorEventLoop)


async def serve_browser_worker():
    _require_isolated_stack()
    from app.repositories.ticket_jobs import WorkerDatabase
    from app.ticket_worker import TicketWorker

    class OrderClassifier:
        def generate_memory(self, *_args, **_kwargs):
            return '{"issue":"order"}'

    async with AsyncConnectionPool(os.environ["TICKET_BROWSER_WORKER_DSN"], min_size=1,
                                   max_size=2, open=False) as pool:
        await TicketWorker(WorkerDatabase(pool), OrderClassifier(), None).serve(asyncio.Event())


def verify_ticket_browser(playwright, env, output):
    customer = create_user()
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        try:
            password = uuid.uuid4().hex
            conn.execute(sql.SQL("alter role shoppilot_ticket_worker password {}").format(sql.Literal(password)))
            dsn = make_conninfo(ADMIN_DATABASE_URL, user="shoppilot_ticket_worker", password=password)
            worker = [sys.executable, "-B", "-m", "tests.run_phase8_browser", "--ticket-browser-worker"]
            with server(worker, env=env | {"TICKET_BROWSER_WORKER_DSN": dsn}):
                subprocess.run([*playwright, "--output", output, "-g", TICKET_BROWSER_CASE],
                               cwd=WEB, check=True, env=env | {"E2E_TICKET_CUSTOMER": json.dumps({
                                   "id": customer.id, "email": customer.email, "password": TEMP_PASSWORD,
                               })})
            jobs = conn.execute(
                "select j.generation,j.status,j.outcome from shoppilot_ticket.jobs j "
                "join public.tickets t on t.id=j.ticket_id where t.customer_id=%s order by j.generation",
                (customer.id,),
            ).fetchall()
            assert jobs == [(1, "succeeded", "waiting_customer"), (2, "succeeded", "resolved")]
        finally:
            with conn.transaction():
                tickets = "select id from public.tickets where customer_id=%s"
                conn.execute(f"delete from public.ticket_messages where ticket_id in ({tickets}) "
                             "and in_reply_to_message_id is not null", (customer.id,))
                conn.execute(f"delete from public.ticket_messages where ticket_id in ({tickets})", (customer.id,))
                jobs = conn.execute(
                    f"select id from shoppilot_ticket.jobs where ticket_id in ({tickets}) order by generation desc",
                    (customer.id,),
                ).fetchall()
                for (job_id,) in jobs:
                    conn.execute("delete from shoppilot_ticket.jobs where id=%s", (job_id,))
                conn.execute(f"delete from public.audit_logs where metadata->>'ticket_id' in "
                             f"(select id::text from ({tickets}) owned)", (customer.id,))
            delete_user(customer)


def verify_handoff_browser(playwright, env, output):
    from tests.test_phase_13_handoff import HandoffFixtures
    from tests.test_phase_13_human_decisions import Finance

    admin = create_user(role="admin")
    reviewer = create_user(role="admin")
    customer = create_user()
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        worker_password = uuid.uuid4().hex
        conn.execute(sql.SQL("alter role shoppilot_ticket_worker password {}").format(sql.Literal(worker_password)))
        dsn = make_conninfo(ADMIN_DATABASE_URL, user="shoppilot_ticket_worker", password=worker_password)
        verify_acknowledgement_browser(playwright, env, f"{output}-ack", conn, dsn, admin, customer)
        finance = Finance(conn, dsn, "50.01", customer_id=customer.id)
        fixtures = HandoffFixtures(conn)
        try:
            escalation, refund = finance.proposal()
            ticket = conn.execute(
                "insert into public.tickets(customer_id,subject) values(%s,'Browser handoff') returning id",
                (customer.id,),
            ).fetchone()[0]
            fixtures.created["tickets"].append(ticket)
            fixtures.job(ticket, status="queued")
            review_ticket = fixtures.ticket()
            pending = fixtures.escalation(review_ticket, fixtures.job(review_ticket))
            invalid_ticket = fixtures.ticket()
            invalid = fixtures.escalation(invalid_ticket, fixtures.job(invalid_ticket),
                                          proposal={"required_decision": "support_remedy"})
            stale_ticket = fixtures.ticket()
            stale = fixtures.escalation(stale_ticket, fixtures.job(stale_ticket))
            fixtures.job(stale_ticket, generation=2)
            legacy = conn.execute(
                "insert into public.escalations(conversation_id,type,status) values(%s,'legacy','resolved') returning id",
                (fixtures.conversation(),),
            ).fetchone()[0]
            fixtures.created["escalations"].append(legacy)
            for _ in range(20):
                extra_ticket = fixtures.ticket()
                fixtures.escalation(extra_ticket, fixtures.job(extra_ticket))
            data = {
                "admin": {"id": admin.id, "email": admin.email, "password": TEMP_PASSWORD},
                "reviewer": {"id": reviewer.id, "email": reviewer.email, "password": TEMP_PASSWORD},
                "customer": {"id": customer.id, "email": customer.email, "password": TEMP_PASSWORD},
                "ticket": str(ticket), "escalation": str(escalation), "reviewTicket": str(review_ticket),
                "pending": str(pending), "invalid": str(invalid), "stale": str(stale), "legacy": str(legacy),
            }
            subprocess.run([*playwright, "--output", output, "phase13.spec.ts", "-g", "uses real decision"], cwd=WEB,
                           env=env | {"E2E_PHASE13_FIXTURE": json.dumps(data)}, check=True)
            assert conn.execute(
                "select disposition,reserved_amount,settlement from shoppilot_ticket.refund_decisions where id=%s",
                (refund,),
            ).fetchone() == ("internally_approved", Decimal("50.01"), "not_settled")
            assert conn.execute(
                "select count(*) from shoppilot_ticket.escalation_decisions where escalation_id=%s", (escalation,),
            ).fetchone() == (1,)
            assert dict(conn.execute(
                "select operation,count(*) from shoppilot_ticket.ticket_operations where ticket_id=%s group by operation",
                (ticket,),
            ).fetchall()) == {"admin_message": 3, "takeover": 1, "return_to_ai": 1}
            assert conn.execute(
                "select j.generation,j.status,j.work_scope,m.content "
                "from shoppilot_ticket.jobs j left join public.ticket_messages m on m.id=j.return_input_id "
                "where j.ticket_id=%s order by generation", (ticket,),
            ).fetchall() == [(1, "cancelled", "standard", None), (2, "queued", "nonfinancial", "The package was blue.")]
            assert set(conn.execute(
                "select sender_type,is_internal,count(*) from public.ticket_messages where ticket_id=%s "
                "group by sender_type,is_internal", (ticket,),
            ).fetchall()) == {("customer", False, 1), ("admin", False, 2), ("admin", True, 1)}
        finally:
            fixtures.cleanup()
            finance.cleanup()
            delete_user(admin)
            delete_user(reviewer)
            delete_user(customer)


def verify_acknowledgement_browser(playwright, env, output, conn, dsn, admin, customer):
    from tests.test_phase_13_human_decisions import Finance

    finance = Finance(conn, dsn, "50.00", customer_id=customer.id)
    try:
        escalation, refund = finance.proposal()
        data = {
            "admin": {"id": admin.id, "email": admin.email, "password": TEMP_PASSWORD},
            "escalation": str(escalation),
        }
        subprocess.run(
            [*playwright, "--output", output, "phase13.spec.ts", "-g", "acknowledges"],
            cwd=WEB, env=env | {"E2E_PHASE13_ACK": json.dumps(data)}, check=True,
        )
        assert conn.execute(
            "select reserved_amount,settlement from shoppilot_ticket.refund_decisions where id=%s", (refund,),
        ).fetchone() == (Decimal("50.00"), "not_settled")
        assert conn.execute("select count(*) from shoppilot_ticket.escalation_decisions where escalation_id=%s",
                            (escalation,)).fetchone() == (1,)
    finally:
        finance.cleanup()


def manual_phase16(env, folder):
    from tests.test_documents_units import _build_pdf
    from tests.test_phase_13_handoff import HandoffFixtures
    from tests.test_phase_13_live import human_followup

    password = getpass("Choose a temporary disposable fixture password: ")
    admin = create_user(role="admin", password=password)
    customer = create_user(password=password)
    pdf = Path(folder) / f"manual-workspaces-{uuid.uuid4().hex[:8]}.pdf"
    pdf.write_bytes(_build_pdf(["Synthetic administrator guide. Returns are allowed within 30 days."]))
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        fixtures = HandoffFixtures(conn)
        try:
            review = fixtures.ticket()
            escalation = fixtures.escalation(review, fixtures.job(review))
            handoff, returning = [conn.execute(
                "insert into public.tickets(customer_id, subject) values (%s,%s) returning id",
                (customer.id, name),
            ).fetchone()[0] for name in ("Manual takeover and messages", "Manual return to AI")]
            fixtures.created["tickets"].extend((handoff, returning))
            fixtures.job(handoff, status="queued")
            fixtures.job(returning, status="failed")
            marker = conn.execute(
                "select shoppilot_ticket.admin_ticket_handoff_state(%s,%s)", (admin.id, returning),
            ).fetchone()[0]["expected_state"]
            result = conn.execute(
                "select shoppilot_ticket.admin_takeover(%s,%s,gen_random_uuid(),%s,null)", (admin.id, returning, marker),
            ).fetchone()[0]
            assert result["assignment"]["type"] == "admin"
            input_id = human_followup(conn, returning, admin.id, customer.id, "Please check the delivery status.")
            state = conn.execute(
                "select shoppilot_ticket.admin_ticket_handoff_state(%s,%s)", (admin.id, returning),
            ).fetchone()[0]
            assert state["return_to_ai"]["eligible"]
            overview = conn.execute("select shoppilot_ticket.admin_overview(%s)", (admin.id,)).fetchone()[0]
            base = env["E2E_BASE_URL"]
            print(f"Disposable stack: {env['TEST_STACK_ID']}\nLogin: {base}/login\n"
                  f"Administrator: {admin.email}; customer: {customer.email}; use the password you chose.\n"
                  f"1. {base}/dashboard — open tickets {overview['tickets']['by_status']['open']}; "
                  f"pending escalations {overview['escalations']['pending']}; "
                  f"live claims {overview['jobs']['running_live']}; ready documents {overview['documents']['ready']}.\n"
                  f"2. {pdf} — upload as internal; expected Ready. Confirm public visibility, then delete.\n"
                  f"3. {base}/dashboard/escalations/{escalation} — reject the nonfinancial verify-facts proposal.\n"
                  f"   {base}/dashboard/tickets/{handoff} — take over, send a reply and private note.\n"
                  f"   {base}/tickets/{handoff} — verify as customer in a separate browser profile.\n"
                  f"   {base}/dashboard/tickets/{returning} — return to AI; input {input_id}; "
                  "expect a queued nonfinancial successor, with no worker started.\n"
                  "Cleanup: return here and press Enter; the runner tears down this disposable stack.", flush=True)
            input()
        finally:
            cleanup_browser_documents(conn, env, pdf.stem)
            fixtures.cleanup()
            delete_user(admin)
            delete_user(customer)


def cleanup_browser_documents(conn, env, title_pattern):
    paths = [row[0] for row in conn.execute(
        "select storage_path from public.documents where title like %s", (title_pattern,),
    )]
    if paths:
        key = env["E2E_SERVICE_ROLE_KEY"]
        httpx.request("DELETE", f"{env['E2E_PUBLIC_SUPABASE_URL']}/storage/v1/object/documents",
                      headers={"apikey": key, "Authorization": f"Bearer {key}"},
                      json={"prefixes": paths}, timeout=10).raise_for_status()
    conn.execute("delete from public.documents where title like %s", (title_pattern,))


def verify_overview_browser(playwright, env, output):
    from tests.test_documents_units import _build_pdf
    from tests.test_phase_13_handoff import HandoffFixtures

    with tempfile.TemporaryDirectory() as folder, psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        pdf = Path(folder) / f"e2e-workspaces-valid-{uuid.uuid4().hex[:8]}.pdf"
        pdf.write_bytes(_build_pdf(["Synthetic administrator guide. The return window is within 30 days."]))
        fixtures = HandoffFixtures(conn)
        document = None
        try:
            ticket = fixtures.ticket(status="open")
            subject = "Long administrator ticket subject " + "T" * 150
            conn.execute("update public.tickets set subject=%s where id=%s", (subject, ticket))
            fixtures.customer_message(ticket, "Customer details " + "M" * 250)
            review = fixtures.ticket()
            escalation = fixtures.escalation(review, fixtures.job(review))
            counts = conn.execute(
                "select count(*) from public.tickets where status='open'"
            ).fetchone()[0]
            subprocess.run(
                [*playwright, "--output", f"{output}-overview", "admin-overview.spec.ts"],
                cwd=WEB, env=env | {"E2E_OVERVIEW_FIXTURE": json.dumps({
                    "ticket": str(ticket), "escalation": str(escalation), "open": counts, "subject": subject,
                })}, check=True,
            )
            # Inserted after the overview spec, which asserts an empty corpus.
            title = f"Workspace browser fixture {uuid.uuid4().hex[:8]} " + "D" * 120
            document = conn.execute(
                "insert into public.documents(title,storage_path,status,visibility) "
                "values (%s,%s,'ready','internal') returning id",
                (title, f"workspace-browser-{uuid.uuid4()}.pdf"),
            ).fetchone()[0]
            subprocess.run(
                [*playwright, "--output", f"{output}-workspaces", "admin-workspaces.spec.ts"],
                cwd=WEB, env=env | {"E2E_WORKSPACES_PDF": str(pdf), "E2E_WORKSPACES_FIXTURE": json.dumps({
                    "document": str(document), "title": title,
                })}, check=True,
            )
        finally:
            # A failed ingestion leaves its stored file; the product treats that
            # cleanup as best effort, so the disposable harness removes it.
            cleanup_browser_documents(conn, env, "e2e-workspaces-%")
            if document is not None:
                conn.execute("delete from public.documents where id=%s", (document,))
            fixtures.cleanup()


def verify_analytics_browser(playwright, env, output):
    from datetime import timedelta
    from tests.test_admin_analytics import status, ticket

    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        at = conn.execute(
            "select date_trunc('day', now() at time zone 'UTC') at time zone 'UTC' - interval '1 day'"
        ).fetchone()[0]
        target = ticket(conn, at)
        try:
            status(conn, target, at + timedelta(hours=1), "in_progress", "resolved")
            fixture = {"date": at.date().isoformat()}
            run_env = env | {"E2E_ANALYTICS_FIXTURE": json.dumps(fixture)}
            # The cooldown is database-wide, so each browser case starts clean.
            for index, case in enumerate((
                "renders persisted analytics",
                "supersedes obsolete date requests",
                "does not disclose a delayed response",
                "reduced-motion loading state",
                "reports cooldown and request failures",
            )):
                conn.execute(
                    "delete from shoppilot_guardrail.request_windows where operation='admin_analytics'"
                )
                subprocess.run([*playwright, "--output", f"{output}-analytics-{index}", "--grep", case,
                                "admin-analytics.spec.ts"], cwd=WEB, env=run_env, check=True)
        finally:
            conn.execute("delete from shoppilot_guardrail.request_windows where operation='admin_analytics'")
            conn.execute("delete from public.audit_logs where metadata->>'ticket_id'=%s", (str(target),))
            conn.execute("delete from public.tickets where id=%s", (target,))


def manual_analytics(env):
    from datetime import timedelta
    from tests.test_admin_analytics import seed_feedback_tool_example, seed_resolution_example

    password = getpass("Choose a temporary disposable fixture password: ")
    admin = create_user(role="admin", password=password)
    second = create_user(role="admin", password=password)
    customer = create_user(password=password)
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        at = conn.execute("select date_trunc('day', now(), 'UTC') - interval '7 days'").fetchone()[0]
        with conn.transaction():
            seed_resolution_example(conn, at)
            rated = seed_feedback_tool_example(conn, at, customer.id)
        start, through = at.date(), (at + timedelta(days=1)).date()
        url = f"{env['E2E_BASE_URL']}/dashboard/analytics"
        print(f"Analytics: {url}\nAdministrators: {admin.email}, {second.email}; use your chosen password.\n"
              f"1. Last 7 days, including fixture dates {start} and {through}: four first recorded, five resolution "
              "events, median 10800 seconds, p90 16920 seconds. Select Last 1 day, then restore Last 7 days.\n"
              "2. Last 7 days: AI-only 1, human-involved 2, unknown 1; coverage 75%, one proposal and one rejection.\n"
              "3. Last 7 days: 3/5 rated, 2/3 positive; tool success 3/5 and p95 48 ms. "
              "Verify provider unavailable. Press Enter here to replace one positive rating, then refresh.",
              flush=True)
        input()
        feedback = httpx.post(f"{env['API_URL']}/messages/{rated}/feedback", json={"rating": -1},
                              headers=user_headers(customer.access_token), timeout=10)
        assert feedback.status_code == 200, feedback.status_code
        print("Refresh: 3/5 rated and 1/3 positive. Sign out and sign in as the second administrator during a refresh; "
              "verify the old view clears. Press Enter to tear down this disposable stack.", flush=True)
        input()


def run_browser(docker_web, *, manual=False, overview=False, analytics_manual=False, analytics=False):
    _require_isolated_stack()
    assert_empty_rag_corpus()
    with tempfile.TemporaryDirectory(prefix="phase16-browser-") as folder:
        _run_browser(docker_web, manual, overview, folder, analytics_manual, analytics)


def _run_browser(docker_web, manual, overview, folder, analytics_manual=False, analytics=False):
    env = os.environ.copy()
    web_port, api_port = free_port(), free_port()
    while api_port == web_port:
        api_port = free_port()
    http_port = env["TEST_SUPABASE_HTTP_PORT"]
    web_url, api_url = f"http://localhost:{web_port}", f"http://localhost:{api_port}"
    public_supabase = f"http://127.0.0.1:{http_port}"
    env.update({
        "E2E_BASE_URL": web_url,
        "E2E_PUBLIC_SUPABASE_URL": public_supabase,
        "E2E_SERVICE_ROLE_KEY": env["TEST_SUPABASE_SERVICE_ROLE_KEY"],
        "E2E_DISPOSABLE_STACK": env["TEST_STACK_ID"],
        "NEXT_PUBLIC_SUPABASE_URL": public_supabase,
        "NEXT_PUBLIC_SUPABASE_ANON_KEY": env["E2E_ANON_KEY"],
        "NEXT_PUBLIC_API_URL": api_url,
        "SUPABASE_SERVER_URL": public_supabase,
        "API_URL": api_url,
        "GEMINI_API_KEY": "",
        "GEMINI_SHARED_BUDGET": "false",
    })
    if not env["NEXT_PUBLIC_SUPABASE_ANON_KEY"]:
        raise RuntimeError("Disposable Supabase did not return an anon key.")

    if overview or docker_web:
        env["E2E_OVERVIEW_FAILURE_FLAG"] = str(Path(folder) / "overview-timeout")

    api_dir = Path(__file__).resolve().parents[1]
    api_process = docker_api(api_dir, port=api_port, browser_env=env) if docker_web else server(
        [sys.executable, "-B", "-m", "tests.run_phase8_browser", "--api", str(api_port)], env=env,
    )
    with api_process as api:
        if not docker_web:
            wait_for(f"{api_url}/health", api)
        playwright = ["node", "node_modules/@playwright/test/cli.js", "test"]
        if not docker_web:
            web_env = {key: value for key, value in env.items()
                       if not key.startswith(("E2E_", "TEST_", "GEMINI_", "DATABASE_", "ADMIN_DATABASE_"))
                       and key != "SUPABASE_SERVICE_ROLE_KEY"}
            next_cli = ["node", "node_modules/next/dist/bin/next"]
            subprocess.run([*next_cli, "build"], cwd=WEB, env=web_env, check=True)
            with server([*next_cli, "start", "--hostname", "127.0.0.1",
                         "--port", str(web_port)], cwd=WEB, env=web_env) as web:
                wait_for(f"{web_url}/login", web)
                if analytics_manual:
                    manual_analytics(env)
                    return
                if manual:
                    manual_phase16(env, folder)
                    return
                if overview or analytics:
                    if overview:
                        verify_overview_browser(playwright, env, "test-results/host")
                    verify_analytics_browser(playwright, env, "test-results/host")
                    return
                subprocess.run([*playwright, "--output", "test-results/host", "--grep-invert", f"{TICKET_BROWSER_CASE}|Phase 13"],
                               cwd=WEB, env=env, check=True)
                verify_ticket_browser(playwright, env, "test-results/host-ticket")
                verify_handoff_browser(playwright, env, "test-results/host-handoff")
            return

        name = f"{env['TEST_STACK_ID']}_web"
        image = f"{name}:verify"
        docker_env = {
            "NEXT_PUBLIC_API_URL": api_url,
            "NEXT_PUBLIC_SUPABASE_URL": public_supabase,
            "NEXT_PUBLIC_SUPABASE_ANON_KEY": env["E2E_ANON_KEY"],
            "API_URL": f"http://{env['TEST_STACK_ID']}_api:8000",
            "SUPABASE_SERVER_URL": f"http://supabase_kong_{env['TEST_STACK_ID']}:8000",
            "NEXT_TELEMETRY_DISABLED": "1",
        }
        subprocess.run(["docker", "build", "-t", image, str(WEB)], check=True)
        try:
            params = [arg for key in docker_env for arg in ("-e", key)]
            with server(["docker", "run", "--rm", "--name", name,
                         "-p", f"127.0.0.1:{web_port}:3000", "--network", f"supabase_network_{env['TEST_STACK_ID']}",
                         *params, image, "sh", "-c", "npm run build && exec npm run start -- --hostname 0.0.0.0"],
                        env={**env, **docker_env}) as web:
                try:
                    wait_for(f"{web_url}/login", web, timeout=180)
                    if not overview:
                        subprocess.run([*playwright, "--output", "test-results/docker", "--grep-invert",
                                        f"{TICKET_BROWSER_CASE}|Phase 13"], cwd=WEB, env=env, check=True)
                        verify_ticket_browser(playwright, env, "test-results/docker-ticket")
                        verify_handoff_browser(playwright, env, "test-results/docker-handoff")
                    verify_overview_browser(playwright, env, "test-results/docker")
                    verify_analytics_browser(playwright, env, "test-results/docker")
                finally:
                    subprocess.run(["docker", "stop", name], check=False)
                    web.wait(timeout=20)
        finally:
            subprocess.run(["docker", "image", "rm", image], check=False)


@contextmanager
def docker_api(api_dir, *, port=None, browser_env=None):
    stack = os.environ["TEST_STACK_ID"]
    name = f"{stack}_api"
    image = f"{name}:verify"
    dsn = urlsplit(os.environ["TEST_DATABASE_URL"])
    port = port or free_port()
    container_env = {
        "DATABASE_URL": dsn._replace(netloc=f"{dsn.username}:{dsn.password}@supabase_db_{stack}:5432").geturl(),
        "SUPABASE_URL": f"http://supabase_kong_{stack}:8000",
        "SUPABASE_SERVICE_ROLE_KEY": os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"],
        "INGESTION_RECOVERY_INTERVAL_SECONDS": "3600",
        "GEMINI_API_KEY": "",
        "GEMINI_SHARED_BUDGET": "false",
    }
    mounts, command = [], []
    if browser_env:
        container_env.update({
            "TEST_STACK_ID": stack,
            "E2E_BASE_URL": browser_env["E2E_BASE_URL"],
            "E2E_OVERVIEW_FAILURE_FLAG": "/fixture-flags/overview-timeout",
            "PYTHONPATH": "/app",
        })
        providers = Path(__file__).with_name("browser_providers.py")
        flags = Path(browser_env["E2E_OVERVIEW_FAILURE_FLAG"]).parent
        mounts = ["--mount", f"type=bind,source={providers},target=/browser_providers.py,readonly",
                  "--mount", f"type=bind,source={flags},target=/fixture-flags,readonly"]
        command = ["python", "-B", "/browser_providers.py"]
    subprocess.run(["docker", "build", "-t", image, str(api_dir)], check=True)
    try:
        params = [arg for key in container_env for arg in ("-e", key)]
        with server(["docker", "run", "--rm", "--name", name,
                     "--network", f"supabase_network_{stack}",
                     "-p", f"127.0.0.1:{port}:8000", *params, *mounts, image, *command],
                    env=os.environ | container_env) as api:
            try:
                wait_for(f"http://127.0.0.1:{port}/health/db", api)
                yield f"http://127.0.0.1:{port}"
            finally:
                subprocess.run(["docker", "stop", name], check=False)
                api.wait(timeout=20)
    finally:
        subprocess.run(["docker", "image", "rm", image], check=False)


def run_docker_api():
    _require_isolated_stack()
    api_dir = Path(__file__).resolve().parents[1]
    with docker_api(api_dir):
        print("Frozen Docker API started with the restricted role and direct checkpoint connections.")

    with tempfile.TemporaryDirectory(prefix="shoppilot_phase9_rollback_") as exported:
        archive = subprocess.check_output(
            ["git", "archive", PHASE_8_BASELINE, "services/api"], cwd=api_dir.parents[1],
        )
        with tarfile.open(fileobj=io.BytesIO(archive)) as source:
            source.extractall(exported, filter="data")
        user = create_user()
        conversation, client_message, prompt = uuid.uuid4(), uuid.uuid4(), "Rollback verification"
        try:
            with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
                conn.execute(
                    "INSERT INTO public.conversations (id, user_id, title) VALUES (%s,%s,'Rollback')",
                    (conversation, user.id),
                )
                question = conn.execute(
                    "INSERT INTO public.messages(conversation_id,role,content,client_message_id) "
                    "VALUES (%s,'user',%s,%s) RETURNING id",
                    (conversation, prompt, client_message),
                ).fetchone()[0]
                conn.execute(
                    "INSERT INTO public.messages(conversation_id,role,content,reply_to_message_id) "
                    "VALUES (%s,'assistant','Committed Phase 9 reply',%s)",
                    (conversation, question),
                )
            with docker_api(Path(exported) / "services" / "api") as url:
                response = httpx.post(
                    f"{url}/conversations/{conversation}/messages",
                    headers=user_headers(user.access_token),
                    json={"message": prompt, "client_message_id": str(client_message)}, timeout=10,
                )
                if response.status_code != 200 or "Committed Phase 9 reply" not in response.text or "event: done" not in response.text:
                    raise RuntimeError("Phase 8 Docker rollback could not replay a committed exchange")
            print("Phase 8 Docker API started on the additive schema and replayed an owned committed reply.")
        finally:
            delete_user(user)

    verify_phase10_rollback(api_dir)


def verify_phase10_rollback(api_dir):
    """Run the archived Phase 10 container with Phase 11 data and V2 heads intact."""
    stack_env = os.environ | {"E2E_BASE_URL": "http://127.0.0.1"}
    customer, other = create_user(), create_user()
    headers = user_headers(customer.access_token)
    conversation_ids = [uuid.uuid4() for _ in range(3)]
    cases = {}
    question = "Show me my orders."

    def post(url, conversation, key, text):
        response = httpx.post(f"{url}/conversations/{conversation}/messages", headers=headers,
                              json={"message": text, "client_message_id": str(key)}, timeout=15)
        assert response.status_code == 200 and "event: done" in response.text, "Rollback chat send failed"
        return dict(_parse_sse(response.text))["assistant_message"]

    try:
        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            order = conn.execute(
                "INSERT INTO public.orders(customer_id,total) VALUES (%s,31.23) RETURNING id", (customer.id,),
            ).fetchone()[0]
            for conversation in conversation_ids:
                watermark = seed_pairs(conn, customer.id, conversation, 11)[0]
                conn.execute("UPDATE public.conversations SET summary=%s,summary_through_message_id=%s WHERE id=%s",
                             ('{"topics":["return policy"]}', watermark, conversation))
                cases[conversation] = {"watermark": watermark, "key": uuid.uuid4(), "retry": uuid.uuid4()}
        port = free_port()
        url = f"http://127.0.0.1:{port}"
        payload = {"subject": "Synthetic Phase 11 rollback ticket", "client_request_id": str(uuid.uuid4())}
        with server([sys.executable, "-B", "-m", "tests.run_phase8_browser", "--api", str(port)],
                    cwd=api_dir, env=stack_env) as phase11:
            wait_for(f"{url}/health/db", phase11)
            for conversation, case in cases.items():
                case["reply"] = post(url, conversation, case["key"], question)
                assert str(order) in case["reply"]["content"]
                feedback = httpx.post(f"{url}/messages/{case['reply']['id']}/feedback", headers=headers,
                                      json={"rating": 1}, timeout=10)
                assert feedback.status_code == 200
            creation = httpx.post(f"{url}/tickets", headers=headers, json=payload, timeout=10)
            assert creation.status_code == 201
            ticket = creation.json()["id"]

        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            for index, (conversation, case) in enumerate(cases.items()):
                case["user_message"] = conn.execute(
                    "INSERT INTO public.messages(conversation_id,role,content,client_message_id) "
                    "VALUES (%s,'user','Thank you',%s) RETURNING id", (conversation, case["retry"]),
                ).fetchone()[0]
                if index:
                    thread = conn.execute("SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s",
                                          (conversation,)).fetchone()[0]
                    checkpoints = conn.execute(
                        "SELECT checkpoint_id FROM shoppilot_checkpoint.checkpoints "
                        "WHERE thread_id=%s AND metadata->>%s='2' ORDER BY checkpoint_id",
                        (thread, GRAPH_VERSION_KEY),
                    ).fetchall()
                    last = checkpoints[0 if index == 1 else -2][0]
                    conn.execute("DELETE FROM shoppilot_checkpoint.checkpoints WHERE thread_id=%s AND checkpoint_id>%s",
                                 (thread, last))

        with tempfile.TemporaryDirectory(prefix="shoppilot_phase11_rollback_") as exported:
            archive = subprocess.check_output(
                ["git", "archive", PHASE_10_BASELINE, "services/api"], cwd=api_dir.parents[1],
            )
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(exported, filter="data")
            with docker_api(Path(exported) / "services" / "api") as phase10_url:
                for conversation, case in cases.items():
                    replay = post(phase10_url, conversation, case["key"], question)
                    assert replay["id"] == case["reply"]["id"] and replay["feedback_rating"] == 1
                    assert replay["content"] == case["reply"]["content"]
                    fresh = post(phase10_url, conversation, case["retry"], "Thank you")
                    assert fresh["reply_to_message_id"] == str(case["user_message"]) and fresh["content"] == "You’re welcome!"
                other_response = httpx.get(f"{phase10_url}/conversations/{conversation_ids[0]}/messages",
                                           headers=user_headers(other.access_token), timeout=10)
                assert other_response.status_code == 404
                replay = httpx.post(f"{phase10_url}/tickets", headers=headers, json=payload, timeout=10)
                assert replay.status_code == 201 and replay.json()["id"] == ticket

        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            for conversation, case in cases.items():
                assert conn.execute("SELECT summary,summary_through_message_id FROM public.conversations WHERE id=%s",
                                    (conversation,)).fetchone() == ('{"topics":["return policy"]}', case["watermark"])
                assert conn.execute("SELECT business_reference_kind,business_reference_ids FROM public.messages WHERE id=%s",
                                    (case["reply"]["id"],)).fetchone() == ("order_list", [order])
                try:
                    with conn.transaction():
                        conn.execute("UPDATE public.conversations SET user_id=%s WHERE id=%s", (other.id, conversation))
                except psycopg.errors.CheckViolation as exc:
                    assert exc.diag.constraint_name == "conversations_immutable_owner"
                else:
                    raise AssertionError("Privileged transfer exposed Phase 11 history")
            assert conn.execute("SELECT count(*) FROM public.audit_logs WHERE action='ticket.created' AND metadata->>'ticket_id'=%s",
                                (ticket,)).fetchone() == (1,)
        print(f"Exact Phase 10 Docker binary ({PHASE_10_BASELINE}) served Phase 11 history, feedback, fresh V2 retries and ticket replay.")
    finally:
        delete_user(other)
        delete_user(customer)


def verify_phase9_rollback(api_dir):
    """Start each version alone, then prove replay and an unanswered send on the exact rollback binary."""
    stack_env = os.environ | {
        "DATABASE_URL": os.environ["TEST_DATABASE_URL"],
        "SUPABASE_URL": f"http://127.0.0.1:{os.environ['TEST_SUPABASE_HTTP_PORT']}",
        "SUPABASE_SERVICE_ROLE_KEY": os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"],
        "INGESTION_RECOVERY_INTERVAL_SECONDS": "3600",
        "E2E_BASE_URL": "http://127.0.0.1",
    }
    user = create_user()
    conversation, reply_key, unanswered_key = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    headers = user_headers(user.access_token)
    port = free_port()
    url = f"http://127.0.0.1:{port}"

    def post(key, message):
        response = httpx.post(
            f"{url}/conversations/{conversation}/messages", headers=headers,
            json={"message": message, "client_message_id": str(key)}, timeout=15,
        )
        assert response.status_code == 200 and "event: done" in response.text, "Rollback chat send failed"
        return dict(_parse_sse(response.text))

    try:
        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            watermark = seed_pairs(conn, user.id, conversation, 11)[0]
            summary = '{"topics":["return policy"]}'
            conn.execute(
                "UPDATE public.conversations SET summary=%s,summary_through_message_id=%s WHERE id=%s",
                (summary, watermark, conversation),
            )
        with server([sys.executable, "-B", "-m", "tests.run_phase8_browser", "--api", str(port)],
                    cwd=api_dir, env=stack_env) as v2:
            wait_for(f"{url}/health/db", v2)
            committed = post(reply_key, "Thank you")["assistant_message"]
            feedback = httpx.post(f"{url}/messages/{committed['id']}/feedback", headers=headers,
                                  json={"rating": 1}, timeout=10)
            assert feedback.status_code == 200

        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            thread = conn.execute(
                "SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s", (conversation,),
            ).fetchone()[0]
            # Keep an actual input-only V2 head, with its pending write, to
            # exercise the fence that V1's application-channel test cannot see.
            input_id, input_channels = conn.execute(
                "SELECT checkpoint_id,checkpoint->'channel_values' FROM shoppilot_checkpoint.checkpoints "
                "WHERE thread_id=%s AND metadata->>%s='2' ORDER BY checkpoint_id LIMIT 1",
                (thread, GRAPH_VERSION_KEY),
            ).fetchone()
            assert "schema_version" not in input_channels
            conn.execute("DELETE FROM shoppilot_checkpoint.checkpoints WHERE thread_id=%s AND checkpoint_id<>%s",
                         (thread, input_id))
            prior = conn.execute(
                "INSERT INTO public.messages(conversation_id,role,content,client_message_id) "
                "VALUES (%s,'user','Fresh unanswered rollback question',%s) RETURNING id",
                (conversation, unanswered_key),
            ).fetchone()[0]
        assert asyncio.run(purge(stack_env["DATABASE_URL"]), loop_factory=asyncio.SelectorEventLoop) == 1
        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            for table in ("checkpoints", "checkpoint_writes", "checkpoint_blobs"):
                assert conn.execute(f"SELECT count(*) FROM shoppilot_checkpoint.{table} WHERE thread_id=%s",
                                    (thread,)).fetchone() == (0,)

        with tempfile.TemporaryDirectory(prefix="shoppilot_phase10_rollback_") as exported:
            archive = subprocess.check_output(
                ["git", "archive", PHASE_9_BASELINE, "services/api"], cwd=api_dir.parents[1],
            )
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(exported, filter="data")
            phase9 = Path(exported) / "services" / "api"
            # Inject only the deterministic vector. The empty disposable
            # corpus must skip generation; no live key is passed to V1.
            entrypoint = """
import asyncio, uvicorn
from app.main import app
from app.services import rag
class Embedding:
    def embed_query(self, texts, **kwargs):
        return [[1.0] + [0.0] * 767]
app.dependency_overrides[rag.get_query_embedding_provider] = Embedding
asyncio.run(uvicorn.Server(uvicorn.Config(app, port=PORT)).serve(), loop_factory=asyncio.SelectorEventLoop)
"""
            with server([sys.executable, "-B", "-c", entrypoint.replace("PORT", str(port))],
                        cwd=phase9, env=stack_env | {"PYTHONPATH": str(phase9), "GEMINI_API_KEY": ""}) as v1:
                wait_for(f"{url}/health/db", v1)
                replay = post(reply_key, "Thank you")["assistant_message"]
                assert replay["id"] == committed["id"] and replay["feedback_rating"] == 1
                fresh = post(unanswered_key, "Fresh unanswered rollback question")["assistant_message"]
                assert fresh["reply_to_message_id"] == str(prior) and fresh["citations"] == []

        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            assert conn.execute("SELECT summary,summary_through_message_id FROM public.conversations WHERE id=%s",
                                (conversation,)).fetchone() == (summary, watermark)
            assert conn.execute("SELECT count(*) FROM public.messages WHERE conversation_id=%s",
                                (conversation,)).fetchone() == (26,)
        print(f"Exact Phase 9 ({PHASE_9_BASELINE[:7]}) replayed V2 history and answered a fresh retry after checkpoint-only rollback.")
    finally:
        delete_user(user)


def verify_phase11_rollback(api_dir):
    """Run the exact Phase 11 image on a populated Phase 12 schema."""
    _require_isolated_stack()
    baseline = "177acb86d42ebd690aa13d6f7e320008fa95b1c0"
    customer = create_user()
    headers = user_headers(customer.access_token)
    original = {"subject": "Missing item", "client_request_id": str(uuid.uuid4())}
    during = {"subject": "Order status", "client_request_id": str(uuid.uuid4())}
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    conversation = uuid.uuid4()
    chat_body = {"message": "Thank you", "client_message_id": str(uuid.uuid4())}
    ticket = None

    def create(base, payload):
        response = httpx.post(f"{base}/tickets",headers=headers,json=payload,timeout=10)
        assert response.status_code == 201
        return response.json()["id"]

    def chat(base, payload):
        response = httpx.post(f"{base}/conversations/{conversation}/messages",
                              headers=headers,json=payload,timeout=15)
        assert response.status_code == 200 and "event: done" in response.text
        return dict(_parse_sse(response.text))["assistant_message"]["id"]

    try:
        with server([sys.executable,"-B","-m","tests.run_phase8_browser","--api",str(port)],
                    cwd=api_dir,env=os.environ | {"E2E_BASE_URL":"http://127.0.0.1"}) as updated:
            wait_for(f"{url}/health/db",updated)
            ticket = create(url,original)
            chat_id = chat(url,chat_body)
            with psycopg.connect(ADMIN_DATABASE_URL,connect_timeout=5) as conn:
                claimed = conn.execute("select shoppilot_ticket.claim(%s)",(uuid.uuid4(),)).fetchone()[0]
                params = (claimed["id"],claimed["token"])
                assert conn.execute("select shoppilot_ticket.start(%s,%s)",params).fetchone()[0]
                outcome = conn.execute(
                    """select shoppilot_ticket.complete(%s,%s,'{"route":"missing"}')""",params,
                ).fetchone()[0]
                assert outcome["status"] == "escalated"

        with tempfile.TemporaryDirectory(prefix="shoppilot_phase12_rollback_") as exported:
            archive = subprocess.check_output(["git","archive",baseline,"services/api"],cwd=api_dir.parents[1])
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(exported,filter="data")
            with docker_api(Path(exported)/"services"/"api") as old_url:
                assert create(old_url,original) == ticket
                late = create(old_url,during)
                assert create(old_url,during) == late
                assert chat(old_url,chat_body) == chat_id
                assert chat(old_url,chat_body | {"client_message_id":str(uuid.uuid4())}) != chat_id
                history = httpx.get(f"{old_url}/tickets/{ticket}/messages",headers=headers,timeout=10)
                assert history.status_code == 200 and history.json()["items"][0]["id"] == outcome["message_id"]

        with psycopg.connect(ADMIN_DATABASE_URL,connect_timeout=5) as conn:
            assert conn.execute("select count(*) from public.escalations where id=%s",
                                (outcome["escalation_id"],)).fetchone() == (1,)
            assert conn.execute("select count(*) from shoppilot_ticket.jobs where ticket_id=%s",(late,)).fetchone() == (0,)
            assert conn.execute("select shoppilot_ticket.schedule_existing(%s,'historical',null)",(late,)).fetchone() == (
                "eligible",
            )
            assert conn.execute(
                "select shoppilot_ticket.schedule_existing(%s,'historical',null,false)",(late,),
            ).fetchone() == ("scheduled",)
            claimed = conn.execute("select shoppilot_ticket.claim(%s)",(uuid.uuid4(),)).fetchone()[0]
            assert claimed["id"] != outcome["job_id"]
        print(f"Exact Phase 11 Docker binary ({baseline}) retained chat, AI ticket messages and review, then re-enrolled the rollback ticket.")
    finally:
        with psycopg.connect(ADMIN_DATABASE_URL,connect_timeout=5) as conn:
            conn.execute("delete from public.escalations where ticket_id=%s",(ticket,))
            conn.execute("delete from public.ticket_messages where ticket_id=%s",(ticket,))
            conn.execute("delete from shoppilot_ticket.jobs where ticket_id in "
                         "(select id from public.tickets where customer_id=%s)",(customer.id,))
            conn.execute("delete from public.audit_logs where metadata->>'ticket_id' in "
                         "(select id::text from public.tickets where customer_id=%s)",(customer.id,))
        delete_user(customer)


def verify_phase11_financial_retention(api_dir):
    """Verify retained synthetic business records across the exact Phase 11 binary."""
    _require_isolated_stack()
    from tests.test_phase_12_financial_facts import (
        complete_refund, confirm_refund, enqueue_refund_ticket, refund_claim, seed_current_order,
    )

    baseline = "177acb86d42ebd690aa13d6f7e320008fa95b1c0"
    customer = create_user()
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True, connect_timeout=5) as conn:
        order, _, policy, _ = seed_current_order(conn, "50.00", customer_id=customer.id)
        ticket = enqueue_refund_ticket(conn, order, "I request a full refund for my linked order", customer_id=customer.id)
        prompt = complete_refund(conn, refund_claim(conn))
        confirm_refund(conn, ticket, prompt["message_id"], customer_id=customer.id)
        outcome = complete_refund(conn, refund_claim(conn))

        def retained():
            return conn.execute(
                """
                select to_jsonb(r),to_jsonb(e),to_jsonb(p),to_jsonb(m),to_jsonb(j),
                       (select count(*) from public.audit_logs a where a.metadata->>'job_id'=j.id::text)
                from shoppilot_ticket.refund_decisions r
                join public.escalations e on e.refund_decision_id=r.id
                join shoppilot_ticket.return_policies p on p.id=r.policy_id
                join public.ticket_messages m on m.ai_job_id=r.job_id
                join shoppilot_ticket.jobs j on j.id=r.job_id
                where r.id=%s and r.ticket_id=%s and p.id=%s and r.reserved_amount=50
                  and r.disposition='internally_approved' and r.settlement='not_settled'
                """,(outcome["refund_decision_id"],ticket,policy),
            ).fetchone()

        before = retained()
        assert before is not None
        with tempfile.TemporaryDirectory(prefix="shoppilot_phase12_financial_rollback_") as exported:
            archive = subprocess.check_output(["git","archive",baseline,"services/api"],cwd=api_dir.parents[1])
            with tarfile.open(fileobj=io.BytesIO(archive)) as source:
                source.extractall(exported,filter="data")
            with docker_api(Path(exported)/"services"/"api") as old_url:
                headers = user_headers(customer.access_token)
                detail = httpx.get(f"{old_url}/tickets/{ticket}",headers=headers,timeout=10)
                assert detail.status_code == 200 and detail.json()["status"] == "escalated"
                history = httpx.get(f"{old_url}/tickets/{ticket}/messages",headers=headers,timeout=10)
                assert history.status_code == 200
                assert any(message["id"]==outcome["message_id"] and "No refund was issued." in message["content"]
                           for message in history.json()["items"])
                assert retained() == before
        assert retained() == before
    print(f"Exact Phase 11 Docker binary ({baseline}) preserved the synthetic reservation, decision, policy, escalation, message, job and audits.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", type=int)
    parser.add_argument("--docker-web", action="store_true")
    parser.add_argument("--docker-api", action="store_true")
    parser.add_argument("--phase9-rollback", action="store_true")
    parser.add_argument("--phase11-rollback", action="store_true")
    parser.add_argument("--phase11-financial-retention", action="store_true")
    parser.add_argument("--ticket-browser-worker", action="store_true")
    parser.add_argument("--phase13-manual", action="store_true")
    parser.add_argument("--phase17-manual", action="store_true")
    parser.add_argument("--overview-browser", action="store_true")
    parser.add_argument("--analytics-browser", action="store_true")
    args = parser.parse_args()
    if args.api:
        serve_api(args.api)
    elif args.docker_api:
        run_docker_api()
    elif args.phase9_rollback:
        _require_isolated_stack()
        verify_phase9_rollback(Path(__file__).resolve().parents[1])
    elif args.phase11_rollback:
        verify_phase11_rollback(Path(__file__).resolve().parents[1])
    elif args.phase11_financial_retention:
        verify_phase11_financial_retention(Path(__file__).resolve().parents[1])
    elif args.ticket_browser_worker:
        asyncio.run(serve_browser_worker(), loop_factory=asyncio.SelectorEventLoop)
    else:
        run_browser(args.docker_web, manual=args.phase13_manual, overview=args.overview_browser,
                    analytics_manual=args.phase17_manual, analytics=args.analytics_browser)
