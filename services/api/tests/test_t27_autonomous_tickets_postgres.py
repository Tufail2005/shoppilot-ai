"""Disposable PostgreSQL integration tests for Phase 27 (T-27.1..T-27.5, Journeys A-G)."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg_pool import AsyncConnectionPool
import pytest

from app.auth import get_current_user
from app.main import app
from app.repositories.ticket_jobs import WorkerDatabase
from app.ticket_worker import TicketWorker
from tests.conftest import ADMIN_DATABASE_URL, TEST_USERS, _override_get_current_user

CUSTOMER_ID = UUID(TEST_USERS["customer"])
OTHER_CUSTOMER_ID = UUID(TEST_USERS["david"])
ADMIN_ID = UUID(TEST_USERS["admin"])


@pytest.fixture
def worker_dsn():
    marker = os.environ.get("TEST_STACK_ID", "")
    assert marker.startswith("shoppilot_phase610_"), "Use the disposable verification runner"
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        password = uuid4().hex
        conn.execute(
            sql.SQL("alter role shoppilot_ticket_worker password {}").format(
                sql.Literal(password)
            )
        )
        yield make_conninfo(
            ADMIN_DATABASE_URL, user="shoppilot_ticket_worker", password=password
        )


def _create_order(
    *,
    customer_id: UUID,
    status: str,
    total: Decimal,
    currency: str = "INR",
    stock: int = 10,
) -> tuple[UUID, UUID]:
    with psycopg.connect(ADMIN_DATABASE_URL) as conn:
        with conn.transaction():
            prod = conn.execute(
                """
                insert into public.products (sku, name, description, price, currency, stock, category)
                values (%s, %s, %s, %s, %s, %s, 'audio')
                returning id
                """,
                (f"T27-{uuid4().hex[:8]}", "T27 Test Product", "Test item", total, currency, stock),
            ).fetchone()[0]
            if status == "delivered":
                order_id = conn.execute(
                    """
                    insert into public.orders (customer_id, status, total, currency, created_at)
                    values (%s, %s::public.order_status, %s, %s, now() - interval '3 days')
                    returning id
                    """,
                    (customer_id, status, total, currency),
                ).fetchone()[0]
            else:
                order_id = conn.execute(
                    """
                    insert into public.orders (customer_id, status, total, currency)
                    values (%s, %s::public.order_status, %s, %s)
                    returning id
                    """,
                    (customer_id, status, total, currency),
                ).fetchone()[0]
            conn.execute(
                """
                insert into public.order_items (order_id, product_id, quantity, price)
                values (%s, %s, 1, %s)
                """,
                (order_id, prod, total),
            )
            conn.execute(
                """
                insert into public.audit_logs (actor_id, actor_type, action, resource, metadata)
                values (%s, 'customer', 'order.created', 'public.orders',
                        jsonb_build_object('order_id', %s::text))
                """,
                (customer_id, str(order_id)),
            )
            if status in ("confirmed", "shipped", "delivered"):
                req_id = uuid4()
                conn.execute(
                    """
                    insert into public.payments (
                        order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint
                    )
                    values (%s, %s, %s, %s, 'succeeded', %s, sha256(%s::text::bytea))
                    """,
                    (order_id, customer_id, total, currency, req_id, str(req_id)),
                )
            if status == "delivered":
                conn.execute(
                    """
                    insert into public.audit_logs (actor_id, actor_type, action, resource, metadata, created_at)
                    values (%s, 'admin', 'order.fulfilment_updated', 'public.orders',
                            jsonb_build_object('order_id', %s::text, 'previous_status', 'shipped', 'new_status', 'delivered'),
                            now() - interval '1 day')
                    """,
                    (ADMIN_ID, str(order_id)),
                )
    return order_id, prod


def _cleanup_ticket(ticket_id: UUID) -> None:
    with psycopg.connect(ADMIN_DATABASE_URL) as conn:
        with conn.transaction():
            conn.execute(
                """
                delete from public.audit_logs
                where metadata->>'ticket_id' = %s
                   or metadata->>'decision_id' in (
                       select id::text from shoppilot_ticket.refund_decisions where ticket_id = %s
                   )
                   or metadata->>'refund_decision_id' in (
                       select id::text from shoppilot_ticket.refund_decisions where ticket_id = %s
                   )
                   or metadata->>'escalation_id' in (
                       select id::text from public.escalations where ticket_id = %s
                   )
                """,
                (str(ticket_id), ticket_id, ticket_id, ticket_id),
            )
            conn.execute("delete from shoppilot_ticket.escalation_decisions where ticket_id = %s", (ticket_id,))
            conn.execute(
                "delete from public.order_cancellations where refund_decision_id in (select id from shoppilot_ticket.refund_decisions where ticket_id = %s)",
                (ticket_id,),
            )
            conn.execute("delete from public.escalations where ticket_id = %s", (ticket_id,))
            conn.execute("delete from shoppilot_ticket.refund_decisions where ticket_id = %s", (ticket_id,))
            conn.execute("delete from public.ticket_messages where ticket_id = %s", (ticket_id,))
            for (job_id,) in conn.execute(
                "select id from shoppilot_ticket.jobs where ticket_id = %s order by generation desc",
                (ticket_id,),
            ).fetchall():
                conn.execute("delete from shoppilot_ticket.jobs where id = %s", (job_id,))
            conn.execute("delete from public.tickets where id = %s", (ticket_id,))


def _cleanup_order(order_id: UUID, prod_id: UUID) -> None:
    with psycopg.connect(ADMIN_DATABASE_URL) as conn:
        with conn.transaction():
            conn.execute(
                """
                delete from public.audit_logs
                where metadata->>'order_id' = %s
                   or metadata->>'decision_id' in (
                       select id::text from shoppilot_ticket.refund_decisions where order_id = %s
                   )
                   or metadata->>'refund_decision_id' in (
                       select id::text from shoppilot_ticket.refund_decisions where order_id = %s
                   )
                   or metadata->>'return_id' in (
                       select id::text from public.returns where order_id = %s
                   )
                """,
                (str(order_id), order_id, order_id, order_id),
            )
            conn.execute("delete from public.escalations where refund_decision_id in (select id from shoppilot_ticket.refund_decisions where order_id = %s)", (order_id,))
            conn.execute("delete from shoppilot_ticket.refund_decisions where order_id = %s", (order_id,))
            conn.execute("delete from public.returns where order_id = %s", (order_id,))
            conn.execute("delete from public.order_cancellations where order_id = %s", (order_id,))
            conn.execute("delete from public.payments where order_id = %s", (order_id,))
            conn.execute("delete from public.order_items where order_id = %s", (order_id,))
            conn.execute("delete from public.orders where id = %s", (order_id,))
            conn.execute("delete from public.products where id = %s", (prod_id,))


async def _run_worker_once(dsn: str, issue: str) -> bool:
    generation = SimpleNamespace(
        generate_memory=lambda *_args, **_kwargs: f'{{"issue":"{issue}"}}'
    )
    embedding = SimpleNamespace(embed_query=lambda *_args, **_kwargs: [[0.0] * 768])
    async with AsyncConnectionPool(dsn, min_size=1, max_size=2, open=False) as pool:
        await pool.wait(timeout=5)
        worker = TicketWorker(WorkerDatabase(pool), generation, embedding)
        try:
            return await worker.once()
        finally:
            await worker.limiters.aclose()


def test_t27_1_manual_intake_categorization_and_duplicate_race(customer_client):
    order_id, prod_id = _create_order(
        customer_id=CUSTOMER_ID, status="pending", total=Decimal("250.00")
    )
    created_ids: list[UUID] = []
    try:
        def submit(subject: str, desc: str):
            return customer_client.post(
                "/tickets",
                json={"subject": subject, "description": desc, "order_id": str(order_id)},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            r1, r2 = list(
                pool.map(
                    lambda _: submit("Damaged parcel", "The item arrived broken"),
                    range(2),
                )
            )
        codes = sorted([r1.status_code, r2.status_code])
        assert codes == [201, 409]
        winner = r1 if r1.status_code == 201 else r2
        t1_id = UUID(winner.json()["id"])
        created_ids.append(t1_id)
        assert winner.json()["assigned_to_type"] == "ai"
        assert winner.json()["priority"] == "high"

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            cat, job_count = conn.execute(
                """
                select t.category, (select count(*) from shoppilot_ticket.jobs j where j.ticket_id = t.id)
                from public.tickets t where t.id = %s
                """,
                (t1_id,),
            ).fetchone()
            assert cat == "damaged_item"
            assert job_count == 1

        # Unrelated issue on same order is allowed
        r3 = submit("Late delivery", "Courier is delayed")
        assert r3.status_code == 201
        created_ids.append(UUID(r3.json()["id"]))

        # Foreign order rejected
        foreign_order_id, foreign_prod_id = _create_order(
            customer_id=OTHER_CUSTOMER_ID, status="pending", total=Decimal("100.00")
        )
        try:
            r4 = customer_client.post(
                "/tickets",
                json={
                    "subject": "Cancel order",
                    "description": "Cancel foreign",
                    "order_id": str(foreign_order_id),
                },
            )
            assert r4.status_code == 404
        finally:
            _cleanup_order(foreign_order_id, foreign_prod_id)
    finally:
        for tid in created_ids:
            _cleanup_ticket(tid)
        _cleanup_order(order_id, prod_id)


def test_t27_journey_a_info_resolution_and_evidence_gate(customer_client, worker_dsn):
    order_id, prod_id = _create_order(
        customer_id=CUSTOMER_ID, status="confirmed", total=Decimal("300.00")
    )
    t_id = None
    try:
        resp = customer_client.post(
            "/tickets",
            json={
                "subject": "Order status",
                "description": "What is the status of my order?",
                "order_id": str(order_id),
            },
        )
        assert resp.status_code == 201
        t_id = UUID(resp.json()["id"])

        assert asyncio.run(_run_worker_once(worker_dsn, "order_inquiry")) is True

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            status_val, msg = conn.execute(
                """
                select t.status::text, m.content
                from public.tickets t
                join public.ticket_messages m on m.ticket_id = t.id and m.sender_type = 'ai'
                where t.id = %s
                """,
                (t_id,),
            ).fetchone()
            assert status_val == "resolved"
            assert "confirmed" in msg
    finally:
        if t_id:
            _cleanup_ticket(t_id)
        _cleanup_order(order_id, prod_id)


def test_t27_journey_b_auto_approved_inr_cancellation_and_settlement(customer_client, worker_dsn):
    order_id, prod_id = _create_order(
        customer_id=CUSTOMER_ID, status="confirmed", total=Decimal("395.00"), currency="INR", stock=5
    )
    t_id = None
    try:
        resp = customer_client.post(
            "/tickets",
            json={
                "subject": "Cancel my order",
                "description": "Please cancel this order and refund me",
                "order_id": str(order_id),
            },
        )
        assert resp.status_code == 201
        t_id = UUID(resp.json()["id"])

        assert asyncio.run(_run_worker_once(worker_dsn, "cancellation")) is True

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            t_status, o_status, stock, rd_disp, rd_settle, rd_curr = conn.execute(
                """
                select t.status::text, o.status::text, p.stock, rd.disposition, rd.settlement, rd.currency
                from public.tickets t
                join public.orders o on o.id = t.order_id
                join public.order_items oi on oi.order_id = o.id
                join public.products p on p.id = oi.product_id
                join shoppilot_ticket.refund_decisions rd on rd.order_id = o.id
                where t.id = %s
                """,
                (t_id,),
            ).fetchone()
            assert t_status == "resolved"
            assert o_status == "refunded"
            assert stock == 6
            assert rd_disp == "internally_approved"
            assert rd_settle == "settled"
            assert rd_curr == "INR"
    finally:
        if t_id:
            _cleanup_ticket(t_id)
        _cleanup_order(order_id, prod_id)


def test_t27_journey_c_above_limit_escalation_admin_approve_and_notification(client, worker_dsn):
    order_id, prod_id = _create_order(
        customer_id=CUSTOMER_ID, status="confirmed", total=Decimal("1200.00"), currency="INR", stock=4
    )
    t_id = None
    try:
        app.dependency_overrides[get_current_user] = _override_get_current_user(str(CUSTOMER_ID))
        resp = client.post(
            "/tickets",
            json={
                "subject": "Cancel high value order",
                "description": "Please cancel my order",
                "order_id": str(order_id),
            },
        )
        assert resp.status_code == 201
        t_id = UUID(resp.json()["id"])

        assert asyncio.run(_run_worker_once(worker_dsn, "cancellation")) is True

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            t_status, o_status, esc_id, rd_disp, rd_settle = conn.execute(
                """
                select t.status::text, o.status::text, e.id, rd.disposition, rd.settlement
                from public.tickets t
                join public.orders o on o.id = t.order_id
                join public.escalations e on e.ticket_id = t.id
                join shoppilot_ticket.refund_decisions rd on rd.id = e.refund_decision_id
                where t.id = %s
                """,
                (t_id,),
            ).fetchone()
            assert t_status == "escalated"
            assert o_status == "cancelled"
            assert rd_disp == "pending_review"
            assert rd_settle == "not_settled"

        app.dependency_overrides[get_current_user] = _override_get_current_user(str(ADMIN_ID))
        detail = client.get(f"/admin/escalations/{esc_id}")
        assert detail.status_code == 200
        detail_json = detail.json()
        assert detail_json["review"]["actions"] == ["approve"]
        fingerprint = detail_json["proposal"]["fingerprint"]

        approve = client.post(
            f"/admin/escalations/{esc_id}/approve",
            json={
                "expected_fingerprint": fingerprint,
                "client_request_id": str(uuid4()),
                "reason": "Verified cancellation",
            },
        )
        assert approve.status_code == 200
        assert approve.json()["refund"]["settlement"] == "settled"

        # Reconcile again: must not duplicate notification or settlement
        reconcile = client.post("/admin/refunds/reconcile")
        assert reconcile.status_code == 200

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            t_status, o_status, rd_settle, notif_count = conn.execute(
                """
                select t.status::text, o.status::text, rd.settlement,
                       (select count(*) from public.audit_logs al
                        where al.action = 'ticket.customer_notified'
                          and al.metadata->>'escalation_id' = %s)
                from public.tickets t
                join public.orders o on o.id = t.order_id
                join shoppilot_ticket.refund_decisions rd on rd.order_id = o.id
                where t.id = %s
                """,
                (str(esc_id), t_id),
            ).fetchone()
            assert t_status == "resolved"
            assert o_status == "refunded"
            assert rd_settle == "settled"
            assert notif_count == 1
    finally:
        app.dependency_overrides.clear()
        if t_id:
            _cleanup_ticket(t_id)
        _cleanup_order(order_id, prod_id)


def test_t27_journey_d_missing_order_waits_and_resumes(customer_client, worker_dsn):
    order_id, prod_id = _create_order(
        customer_id=CUSTOMER_ID, status="pending", total=Decimal("200.00"), currency="INR", stock=3
    )
    t_id = None
    try:
        resp = customer_client.post(
            "/tickets",
            json={
                "subject": "Cancel my order",
                "description": "Please cancel my order",
            },
        )
        assert resp.status_code == 201
        t_id = UUID(resp.json()["id"])

        assert asyncio.run(_run_worker_once(worker_dsn, "cancellation")) is True

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            t_status, msg_id = conn.execute(
                """
                select t.status::text, m.id
                from public.tickets t
                join public.ticket_messages m on m.ticket_id = t.id and m.clarification_kind = 'order'
                where t.id = %s
                """,
                (t_id,),
            ).fetchone()
            assert t_status == "waiting_customer"

        reply = customer_client.post(
            f"/tickets/{t_id}/messages",
            json={
                "client_message_id": str(uuid4()),
                "in_reply_to_message_id": str(msg_id),
                "content": "Here is the order",
                "order_id": str(order_id),
            },
        )
        assert reply.status_code == 201

        assert asyncio.run(_run_worker_once(worker_dsn, "cancellation")) is True

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            t_status, o_status = conn.execute(
                "select t.status::text, o.status::text from public.tickets t join public.orders o on o.id = t.order_id where t.id = %s",
                (t_id,),
            ).fetchone()
            assert t_status == "resolved"
            assert o_status == "cancelled"
    finally:
        if t_id:
            _cleanup_ticket(t_id)
        _cleanup_order(order_id, prod_id)


def test_t27_journey_e_rejected_return_and_unavailable_cancel(client, worker_dsn):
    shipped_order_id, shipped_prod_id = _create_order(
        customer_id=CUSTOMER_ID, status="shipped", total=Decimal("250.00"), currency="INR"
    )
    deliv_order_id, deliv_prod_id = _create_order(
        customer_id=CUSTOMER_ID, status="delivered", total=Decimal("1500.00"), currency="INR"
    )
    t_shipped = t_deliv = None
    try:
        app.dependency_overrides[get_current_user] = _override_get_current_user(str(CUSTOMER_ID))
        r1 = client.post(
            "/tickets",
            json={"subject": "Cancel shipped", "description": "Cancel it", "order_id": str(shipped_order_id)},
        )
        assert r1.status_code == 201
        t_shipped = UUID(r1.json()["id"])
        assert asyncio.run(_run_worker_once(worker_dsn, "cancellation")) is True

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            t_s, o_s = conn.execute(
                "select t.status::text, o.status::text from public.tickets t join public.orders o on o.id = t.order_id where t.id = %s",
                (t_shipped,),
            ).fetchone()
            assert t_s == "escalated"
            assert o_s == "shipped"

        r2 = client.post(
            "/tickets",
            json={"subject": "Return item", "description": "Return my order", "order_id": str(deliv_order_id)},
        )
        assert r2.status_code == 201
        t_deliv = UUID(r2.json()["id"])
        assert asyncio.run(_run_worker_once(worker_dsn, "return_refund")) is True

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            esc_id = conn.execute(
                "select id from public.escalations where ticket_id = %s", (t_deliv,)
            ).fetchone()[0]
        app.dependency_overrides[get_current_user] = _override_get_current_user(str(ADMIN_ID))
        detail = client.get(f"/admin/escalations/{esc_id}").json()
        assert "reject" in detail["review"]["actions"]

        rej = client.post(
            f"/admin/escalations/{esc_id}/reject",
            json={
                "expected_fingerprint": detail["proposal"]["fingerprint"],
                "client_request_id": str(uuid4()),
                "reason": "Outside policy condition",
            },
        )
        assert rej.status_code == 200

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            t_s, ret_s, rd_disp = conn.execute(
                """
                select t.status::text, r.status, rd.disposition
                from public.tickets t
                join public.returns r on r.order_id = t.order_id
                join shoppilot_ticket.refund_decisions rd on rd.order_id = t.order_id
                where t.id = %s
                """,
                (t_deliv,),
            ).fetchone()
            assert t_s == "closed"
            assert ret_s == "rejected"
            assert rd_disp == "rejected"
    finally:
        app.dependency_overrides.clear()
        if t_shipped:
            _cleanup_ticket(t_shipped)
        if t_deliv:
            _cleanup_ticket(t_deliv)
        _cleanup_order(shipped_order_id, shipped_prod_id)
        _cleanup_order(deliv_order_id, deliv_prod_id)


def test_t27_journey_f_worker_crash_fencing_and_recovery(customer_client, worker_dsn):
    order_id, prod_id = _create_order(
        customer_id=CUSTOMER_ID, status="confirmed", total=Decimal("300.00"), currency="INR", stock=5
    )
    t_id = None
    try:
        resp = customer_client.post(
            "/tickets",
            json={"subject": "Cancel my order", "description": "Cancel and refund", "order_id": str(order_id)},
        )
        assert resp.status_code == 201
        t_id = UUID(resp.json()["id"])

        with psycopg.connect(worker_dsn) as wconn:
            with wconn.transaction():
                claim = wconn.execute(
                    "select shoppilot_ticket.claim(%s)", (uuid4(),)
                ).fetchone()[0]
                job_id = UUID(claim["id"])
                token = UUID(claim["token"])
                assert wconn.execute("select shoppilot_ticket.start(%s, %s)", (job_id, token)).fetchone()[0] is True
                # Commit business action, then simulate crash before complete()
                action_res = wconn.execute(
                    "select shoppilot_ticket.execute_business_action(%s, %s, 'cancel_order', %s, 'crash test')",
                    (job_id, token, str(uuid5(job_id, "cancel_order"))),
                ).fetchone()[0]
                assert action_res["ok"] is True

        # Simulate lease expiry and stale-token rejection
        with psycopg.connect(ADMIN_DATABASE_URL) as aconn:
            with aconn.transaction():
                aconn.execute(
                    "update shoppilot_ticket.jobs set lease_expires_at = clock_timestamp() - interval '5 seconds' where id = %s",
                    (job_id,),
                )
        with psycopg.connect(worker_dsn) as wconn:
            with wconn.transaction():
                assert wconn.execute(
                    "select shoppilot_ticket.execute_business_action(%s, %s, 'cancel_order', %s, 'stale')",
                    (job_id, token, str(uuid5(job_id, "cancel_order"))),
                ).fetchone()[0] is None
                assert wconn.execute(
                    "select shoppilot_ticket.complete(%s, %s, %s::jsonb)",
                    (job_id, token, '{"route":"cancellation","evidence":null}'),
                ).fetchone()[0] is None

                # Recover expired lease and process cleanly on new attempt
                recovered = wconn.execute("select shoppilot_ticket.recover_expired(10::smallint)").fetchone()[0]
                assert recovered >= 1

        with psycopg.connect(ADMIN_DATABASE_URL) as aconn:
            with aconn.transaction():
                aconn.execute(
                    "update shoppilot_ticket.jobs set available_at = clock_timestamp() - interval '1 second' where id = %s",
                    (job_id,),
                )

        assert asyncio.run(_run_worker_once(worker_dsn, "cancellation")) is True

        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            t_status, stock, rd_count = conn.execute(
                """
                select t.status::text, p.stock,
                       (select count(*) from shoppilot_ticket.refund_decisions rd where rd.order_id = o.id)
                from public.tickets t
                join public.orders o on o.id = t.order_id
                join public.order_items oi on oi.order_id = o.id
                join public.products p on p.id = oi.product_id
                where t.id = %s
                """,
                (t_id,),
            ).fetchone()
            assert t_status == "resolved"
            assert stock == 6
            assert rd_count == 1
    finally:
        if t_id:
            _cleanup_ticket(t_id)
        _cleanup_order(order_id, prod_id)
