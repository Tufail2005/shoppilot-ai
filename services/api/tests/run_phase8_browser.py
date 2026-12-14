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
import threading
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
from app.repositories.checkpoints import GRAPH_VERSION, GRAPH_VERSION_KEY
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


def wait_for(url, process, *, timeout=90, marker=None):
    deadline = time.monotonic() + timeout
    while process.poll() is None and time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=5, trust_env=False)
            if (response.is_success and (marker is None or marker in response.text)) or (
                marker is None and response.is_redirect
            ):
                return
        except httpx.RequestError:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"Disposable server did not become ready: {url}")


def wait_for_web(url, process, build_id, *, timeout=90):
    if not build_id or not all(char.isascii() and (char.isalnum() or char in "_-") for char in build_id):
        raise RuntimeError("Invalid disposable Next build identity.")
    wait_for(f"{url}/_next/static/{build_id}/_buildManifest.js", process, timeout=timeout,
             marker="__BUILD_MANIFEST")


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
        def generate_memory(self, _instruction, payload, *_args, **_kwargs):
            text = payload.lower()
            if any(word in text for word in ("damaged", "broken", "cracked", "defective")):
                return '{"issue":"damaged_item"}'
            if any(word in text for word in ("return", "send back")):
                return '{"issue":"return_refund"}'
            if "cancel" in text:
                return '{"issue":"cancellation"}'
            if any(word in text for word in ("policy", "return window", "how many days")):
                return '{"issue":"policy_question"}'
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

    password = os.environ.get("PHASE13_MANUAL_PASSWORD")
    if not password:
        password = (
            getpass("Choose a temporary disposable fixture password: ")
            if sys.stdin.isatty()
            else f"Manual-{uuid.uuid4().hex[:12]}!"
        )
    admin = create_user(role="admin", password=password)
    customer = create_user(password=password)
    other_customer = create_user(password=password)
    pdf = Path(folder) / f"manual-workspaces-{uuid.uuid4().hex[:8]}.pdf"
    pdf.write_bytes(_build_pdf(["Synthetic administrator guide. Returns are allowed within 30 days."]))
    public_doc = None
    created_orders = []
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        fixtures = HandoffFixtures(conn)
        worker_password = uuid.uuid4().hex
        conn.execute(sql.SQL("alter role shoppilot_ticket_worker password {}").format(sql.Literal(worker_password)))
        worker_dsn = make_conninfo(ADMIN_DATABASE_URL, user="shoppilot_ticket_worker", password=worker_password)
        worker_cmd = [sys.executable, "-B", "-m", "tests.run_phase8_browser", "--ticket-browser-worker"]
        try:
            public_doc = conn.execute(
                "insert into public.documents(title,storage_path,status,visibility) "
                "values ('Store returns policy',%s,'ready','public') returning id",
                (f"manual-public-{uuid.uuid4()}.pdf",),
            ).fetchone()[0]
            public_vector = "[1,0.1," + ",".join(["0"] * 766) + "]"
            conn.execute(
                "insert into public.document_chunks(document_id,chunk_index,content,embedding) "
                "values (%s,0,%s,%s::extensions.vector)",
                (public_doc, "Customers may return eligible products within 30 days.", public_vector),
            )

            products = conn.execute(
                "select id, sku, name, price, currency, stock from public.products order by price asc"
            ).fetchall()
            low_prod = next((p for p in products if p[4] == "INR" and p[3] <= Decimal("500.00") and p[5] >= 5), products[0])
            high_prod = next((p for p in products if p[4] == "INR" and p[3] > Decimal("500.00") and p[5] >= 5), products[-1])

            def _seed_order(owner_id, prod, status, *, paid=False, expired=False):
                exp = conn.execute(
                    "select now() - interval '5 minutes'" if expired else "select now() + interval '30 minutes'"
                ).fetchone()[0]
                oid = conn.execute(
                    "insert into public.orders(customer_id, status, total, currency, expires_at) "
                    "values (%s, %s::public.order_status, %s, %s, %s) returning id",
                    (owner_id, status, prod[3], prod[4], exp),
                ).fetchone()[0]
                conn.execute(
                    "insert into public.order_items(order_id, product_id, quantity, price) "
                    "values (%s, %s, 1, %s)",
                    (oid, prod[0], prod[3]),
                )
                if paid:
                    req_id = uuid.uuid4()
                    conn.execute(
                        "insert into public.payments(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, %s, %s, 'succeeded', %s, sha256(%s::text::bytea))",
                        (oid, owner_id, prod[3], prod[4], req_id, str(req_id)),
                    )
                if status == "delivered":
                    conn.execute(
                        "insert into public.audit_logs(actor_id, actor_type, action, resource, metadata, created_at) "
                        "values (%s, 'admin', 'order.fulfilment_updated', 'public.orders', "
                        "jsonb_build_object('order_id', %s::text, 'previous_status', 'shipped', 'new_status', 'delivered'), now() - interval '1 day')",
                        (admin.id, str(oid)),
                    )
                created_orders.append(oid)
                return oid

            pending_order = _seed_order(customer.id, low_prod, "pending")
            expired_order = _seed_order(customer.id, low_prod, "pending", expired=True)
            paid_low_order = _seed_order(customer.id, low_prod, "confirmed", paid=True)
            paid_high_order = _seed_order(customer.id, high_prod, "confirmed", paid=True)
            delivered_order = _seed_order(customer.id, low_prod, "delivered", paid=True)
            damaged_order = _seed_order(customer.id, high_prod, "delivered", paid=True)
            ticket_high_order = _seed_order(customer.id, high_prod, "confirmed", paid=True)
            foreign_order = _seed_order(other_customer.id, low_prod, "confirmed", paid=True)

            ticket_high_refund = conn.execute(
                "insert into public.tickets(customer_id, order_id, subject, category) "
                "values (%s, %s, 'Cancel high value order', 'cancellation') returning id",
                (customer.id, ticket_high_order),
            ).fetchone()[0]
            fixtures.created["tickets"].append(ticket_high_refund)
            conn.execute(
                "insert into public.ticket_messages(ticket_id, sender_id, sender_type, content) "
                "values (%s, %s, 'customer', 'Please cancel my order')",
                (ticket_high_refund, customer.id),
            )
            fixtures.job(ticket_high_refund, status="queued")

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

            with server(worker_cmd, env=env | {"TICKET_BROWSER_WORKER_DSN": worker_dsn}):
                print(
                    f"Disposable stack: {env['TEST_STACK_ID']}\n"
                    f"Customer URL: {base}/login\n"
                    f"Administrator URL: {base}/dashboard\n"
                    f"Temporary credentials (password={password}):\n"
                    f"  Customer: {customer.email}\n"
                    f"  Administrator: {admin.email}\n"
                    f"  Other Customer (J13): {other_customer.email}\n"
                    f"Worker configuration: active TicketWorker (--ticket-browser-worker, role=shoppilot_ticket_worker, offline BrowserProvider/OrderClassifier)\n"
                    f"Public knowledge-base fixture: document_id={public_doc}, title='Store returns policy', visibility='public', content='Customers may return eligible products within 30 days.'\n"
                    f"Available test products:\n"
                    + "\n".join(f"  - {p[1]} | {p[2]} | {p[3]} {p[4]} | stock={p[5]} | id={p[0]}" for p in products)
                    + "\nTest order references:\n"
                    f"  - pending_order (J4): {pending_order}\n"
                    f"  - expired_order (J5): {expired_order}\n"
                    f"  - paid_low_order <=500 INR (J6): {paid_low_order}\n"
                    f"  - paid_high_order >500 INR (J7 direct): {paid_high_order}\n"
                    f"  - ticket_high_order >500 INR (J7 ticket-linked): {ticket_high_order} (ticket {ticket_high_refund})\n"
                    f"  - delivered_order (J8): {delivered_order}\n"
                    f"  - damaged_order (J9): {damaged_order}\n"
                    f"  - foreign_order (J13): {foreign_order}\n"
                    f"Provider-failure injection (J12): send 'Simulate provider failure' in /chat or touch {env.get('E2E_PROVIDER_FAILURE_FLAG', '')}\n"
                    f"Admin workspace fixtures:\n"
                    f"  1. {base}/dashboard — open tickets {overview['tickets']['by_status']['open']}; pending escalations {overview['escalations']['pending']}; live claims {overview['jobs']['running_live']}; ready documents {overview['documents']['ready']}.\n"
                    f"  2. {pdf} — upload as internal; expected Ready. Confirm public visibility, then delete.\n"
                    f"  3. {base}/dashboard/escalations/{escalation} — reject the nonfinancial verify-facts proposal.\n"
                    f"     {base}/dashboard/tickets/{handoff} — take over, send a reply and private note.\n"
                    f"     {base}/tickets/{handoff} — verify as customer in a separate browser profile.\n"
                    f"     {base}/dashboard/tickets/{returning} — return to AI; input {input_id}; expect a queued nonfinancial successor.\n"
                    "Cleanup: press Enter (if interactive) or stop the runner to tear down this disposable stack.",
                    flush=True,
                )
                if sys.stdin.isatty():
                    input()
                else:
                    threading.Event().wait()
        finally:
            if public_doc is not None:
                conn.execute("delete from public.documents where id=%s", (public_doc,))
            cleanup_browser_documents(conn, env, pdf.stem)
            for oid in created_orders:
                conn.execute("delete from public.returns where order_id=%s", (oid,))
                conn.execute("delete from public.order_cancellations where order_id=%s", (oid,))
                conn.execute("delete from public.payments where order_id=%s", (oid,))
                conn.execute("delete from public.order_items where order_id=%s", (oid,))
                conn.execute("delete from public.orders where id=%s", (oid,))
            fixtures.cleanup()
            delete_user(other_customer)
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
        internal = None
        public = None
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
            # Seed scoped, cited answers through real retrieval with the controlled provider.
            # The workspaces spec deletes its fixture document, so the answer fixture is separate.
            internal = conn.execute(
                "insert into public.documents(title,storage_path,status,visibility) "
                "values (%s,%s,'ready','internal') returning id",
                (title, f"phase18a-internal-{uuid.uuid4()}.pdf"),
            ).fetchone()[0]
            public = conn.execute(
                "insert into public.documents(title,storage_path,status,visibility) "
                "values ('Store returns policy',%s,'ready','public') returning id",
                (f"phase18a-public-{uuid.uuid4()}.pdf",),
            ).fetchone()[0]
            try:
                vector = "[1," + ",".join(["0"] * 767) + "]"
                match = "Customers may return eligible products within 30 days."
                # Rank the internal document first for admins without changing what customers can retrieve.
                public_vector = "[1,0.1," + ",".join(["0"] * 766) + "]"
                for doc, embedding in [(internal, vector), (public, public_vector)]:
                    conn.execute(
                        "insert into public.document_chunks(document_id,chunk_index,content,embedding) "
                        "values (%s,0,%s,%s::extensions.vector)",
                        (doc, match, embedding),
                    )
                product = conn.execute("select id from public.products order by id limit 1").fetchone()[0]
                subprocess.run(
                    [*playwright, "--output", f"{output}-phase18a", "phase18a.spec.ts"],
                    cwd=WEB, env=env | {"E2E_PHASE18A_FIXTURE": json.dumps({
                        "ticket": str(ticket), "escalation": str(escalation), "product": str(product),
                        "internalTitle": title,
                    })}, check=True,
                )
            finally:
                conn.execute("delete from public.documents where id=%s", (public,))
        finally:
            # A failed ingestion leaves its stored file; the product treats that
            # cleanup as best effort, so the disposable harness removes it.
            cleanup_browser_documents(conn, env, "e2e-workspaces-%")
            for created in (document, internal, public):
                if created is not None:
                    conn.execute("delete from public.documents where id=%s", (created,))
            fixtures.cleanup()


def run_browser(docker_web, *, manual=False, overview=False):
    _require_isolated_stack()
    assert_empty_rag_corpus()
    with tempfile.TemporaryDirectory(prefix="phase16-browser-") as folder:
        _run_browser(docker_web, manual, overview, folder)


def _run_browser(docker_web, manual, overview, folder):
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
        env["E2E_PROVIDER_FAILURE_FLAG"] = str(Path(folder) / "provider-failure")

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
                wait_for_web(web_url, web, (WEB / ".next" / "BUILD_ID").read_text().strip())
                if manual:
                    manual_phase16(env, folder)
                    return
                if overview:
                    verify_overview_browser(playwright, env, "test-results/host")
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
        build_args = [
            arg for key in ("NEXT_PUBLIC_API_URL", "NEXT_PUBLIC_SUPABASE_URL", "NEXT_PUBLIC_SUPABASE_ANON_KEY")
            for arg in ("--build-arg", key)
        ]
        subprocess.run(
            ["docker", "build", "--target", "verification", *build_args, "-t", image, str(WEB)],
            env=env | docker_env, check=True,
        )
        try:
            build_id = subprocess.check_output(
                ["docker", "run", "--rm", "--network", "none", "--entrypoint", "cat", image, "/app/.next/BUILD_ID"],
                text=True,
            ).strip()
            subprocess.run(
                ["docker", "run", "--rm", "--network", "none", "--entrypoint", "node", image, "-e",
                 "console.log(JSON.stringify(require('sharp').versions))"],
                check=True,
            )
            capture_image_inventory(image, "web")
            params = [arg for key in docker_env for arg in ("-e", key)]
            with server(["docker", "run", "--rm", "--name", name,
                          "-p", f"127.0.0.1:{web_port}:3000", "--network", f"supabase_network_{env['TEST_STACK_ID']}",
                          *params, image],
                        env={**env, **docker_env}) as web:
                try:
                    wait_for_web(web_url, web, build_id, timeout=180)
                    if not overview:
                        subprocess.run([*playwright, "--output", "test-results/docker", "--grep-invert",
                                        f"{TICKET_BROWSER_CASE}|Phase 13"], cwd=WEB, env=env, check=True)
                        verify_ticket_browser(playwright, env, "test-results/docker-ticket")
                        verify_handoff_browser(playwright, env, "test-results/docker-handoff")
                    verify_overview_browser(playwright, env, "test-results/docker")
                finally:
                    subprocess.run(["docker", "stop", name], check=False)
                    web.wait(timeout=20)
        finally:
            subprocess.run(["docker", "image", "rm", image], check=False)


def capture_image_inventory(image, component):
    """Write candidate-only image identity and SBOM to the operator's artifact directory."""
    target = os.environ.get("E2E_IMAGE_INVENTORY_DIR")
    if not target:
        return
    directory = Path(target)
    with (directory / f"{component}-image-id.txt").open("xb") as output:
        subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}", image],
                       stdout=output, check=True)
    with (directory / f"{component}-sbom.json").open("xb") as output:
        subprocess.run(["docker", "sbom", image, "--format", "syft-json"], stdout=output, check=True)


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
        if browser_env:
            capture_image_inventory(image, "api")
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
    """Run the archived Phase 10 container against current data and checkpoint heads."""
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
                        "WHERE thread_id=%s AND metadata->>%s=%s ORDER BY checkpoint_id",
                        (thread, GRAPH_VERSION_KEY, str(GRAPH_VERSION)),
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
                    cwd=api_dir, env=stack_env) as current:
            wait_for(f"{url}/health/db", current)
            committed = post(reply_key, "Thank you")["assistant_message"]
            feedback = httpx.post(f"{url}/messages/{committed['id']}/feedback", headers=headers,
                                  json={"rating": 1}, timeout=10)
            assert feedback.status_code == 200

        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            thread = conn.execute(
                "SELECT thread_id FROM shoppilot_checkpoint.threads WHERE conversation_id=%s", (conversation,),
            ).fetchone()[0]
            # Keep the current writer's input-only head, including its pending write.
            input_id, input_channels = conn.execute(
                "SELECT checkpoint_id,checkpoint->'channel_values' FROM shoppilot_checkpoint.checkpoints "
                "WHERE thread_id=%s AND metadata->>%s=%s ORDER BY checkpoint_id LIMIT 1",
                (thread, GRAPH_VERSION_KEY, str(GRAPH_VERSION)),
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
        print(f"Exact Phase 9 ({PHASE_9_BASELINE[:7]}) replayed current chat history and answered a fresh retry after checkpoint-only rollback.")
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
    parser.add_argument("--overview-browser", action="store_true")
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
        run_browser(args.docker_web, manual=args.phase13_manual, overview=args.overview_browser)
