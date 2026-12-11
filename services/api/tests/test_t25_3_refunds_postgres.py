"""PostgreSQL integration tests for Phase 25 T-25.3 deterministic refund settlement."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException

from app.services import refunds as refunds_service
from tests.conftest import LOCAL_SUPABASE_URL
from tests.test_admin_overview import db  # noqa: F401


def _run(coro):
    return asyncio.run(coro)


def _create_user_and_token(db, *, role: str = "customer") -> tuple[str, dict[str, str]]:
    key = os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    email = f"t25_3_{role}_{uuid4().hex[:10]}@example.test"
    password = f"Aa1!{uuid4()}"
    with httpx.Client(base_url=LOCAL_SUPABASE_URL, headers=headers, timeout=10) as auth:
        resp = auth.post(
            "/auth/v1/admin/users",
            json={"email": email, "password": password, "email_confirm": True},
        )
        assert resp.status_code in (200, 201), resp.text
        uid = resp.json()["id"]
        if role != "customer":
            db.execute("update public.profiles set role = %s where id = %s", (role, uid))
            db.commit()
        token_resp = auth.post(
            "/auth/v1/token?grant_type=password",
            json={"email": email, "password": password},
        )
        assert token_resp.status_code == 200, token_resp.text
        token = token_resp.json()["access_token"]
    return uid, {"Authorization": f"Bearer {token}"}


@pytest.fixture
def refund_accounts(db):
    cust_a, headers_a = _create_user_and_token(db, role="customer")
    cust_b, headers_b = _create_user_and_token(db, role="customer")
    admin_id, headers_admin = _create_user_and_token(db, role="admin")
    created_users = [cust_a, cust_b, admin_id]
    started_at = db.execute("select clock_timestamp()").fetchone()[0]
    try:
        yield {
            "customer_a": (cust_a, headers_a),
            "customer_b": (cust_b, headers_b),
            "admin": (admin_id, headers_admin),
        }
    finally:
        db.rollback()
        uid_uuids = [UUID(u) for u in created_users]
        all_order_ids = [
            r[0]
            for r in db.execute(
                "select id from public.orders where customer_id = any(%s)", (uid_uuids,)
            ).fetchall()
        ]
        if all_order_ids:
            db.execute(
                "delete from public.audit_logs where (metadata->>'order_id')::uuid = any(%s)",
                (all_order_ids,),
            )
            db.execute("delete from public.order_cancellations where order_id = any(%s)", (all_order_ids,))
            db.execute(
                "delete from shoppilot_ticket.escalation_decisions where order_id = any(%s)",
                (all_order_ids,),
            )
            db.execute(
                "delete from public.escalations where refund_decision_id in (select id from shoppilot_ticket.refund_decisions where order_id = any(%s))",
                (all_order_ids,),
            )
            db.execute("delete from public.returns where order_id = any(%s)", (all_order_ids,))
            db.execute("delete from shoppilot_ticket.refund_decisions where order_id = any(%s)", (all_order_ids,))
            db.execute(
                "delete from public.ticket_messages where ticket_id in (select id from public.tickets where order_id = any(%s))",
                (all_order_ids,),
            )
            db.execute(
                "delete from shoppilot_ticket.jobs where ticket_id in (select id from public.tickets where order_id = any(%s))",
                (all_order_ids,),
            )
            db.execute("delete from public.tickets where order_id = any(%s)", (all_order_ids,))
            db.execute("delete from public.payments where order_id = any(%s)", (all_order_ids,))
        db.execute("delete from public.audit_logs where actor_id = any(%s)", (uid_uuids,))
        db.execute("delete from public.audit_logs where created_at >= %s", (started_at,))
        order_rows = db.execute(
            """
            select o.id from public.orders o
            where o.customer_id = any(%s)
              and not exists (select 1 from shoppilot_ticket.order_facts f where f.order_id = o.id)
            """,
            (uid_uuids,),
        ).fetchall()
        order_ids = [r[0] for r in order_rows]
        if order_ids:
            db.execute("delete from public.order_items where order_id = any(%s)", (order_ids,))
            db.execute("delete from public.orders where id = any(%s)", (order_ids,))
        db.execute(
            "delete from public.products p where p.category = 'testing' "
            "and not exists (select 1 from public.order_items oi where oi.product_id = p.id)"
        )
        db.commit()


def _seed_paid_order(
    db,
    *,
    customer_id: str,
    status: str = "delivered",
    total: Decimal = Decimal("450.00"),
    currency: str = "INR",
    stock: int = 10,
    with_payment: bool = True,
    with_delivery_audit: bool = True,
) -> tuple[str, str]:
    product_id = str(uuid4())
    order_id = str(uuid4())
    now = datetime.now(timezone.utc)
    created_at = now - timedelta(days=5)
    delivered_at = now - timedelta(days=2)

    db.execute(
        """
        insert into public.products (id, sku, name, description, price, currency, stock, category)
        values (%s, %s, 'T25.3 Test Product', 'Refund test item', %s, 'INR', %s, 'testing')
        """,
        (product_id, f"T253-{uuid4().hex[:8]}", total, stock),
    )
    db.execute(
        """
        insert into public.orders (id, customer_id, status, total, currency, created_at, updated_at)
        values (%s, %s, %s::public.order_status, %s, %s, %s, %s)
        """,
        (order_id, UUID(customer_id), status, total, currency, created_at, delivered_at),
    )
    db.execute(
        """
        insert into public.order_items (order_id, product_id, quantity, price)
        values (%s, %s, 1, %s)
        """,
        (order_id, product_id, total),
    )
    db.execute(
        """
        insert into public.audit_logs (actor_id, actor_type, action, resource, metadata, created_at)
        values (%s, 'customer', 'order.created', 'public.orders', %s::jsonb, %s)
        """,
        (UUID(customer_id), json.dumps({"order_id": order_id}), created_at),
    )
    if with_payment:
        db.execute(
            """
            insert into public.payments (
                order_id, customer_id, amount, currency, status,
                client_request_id, request_fingerprint, created_at
            )
            values (%s, %s, %s, %s, 'succeeded', %s, %s, %s)
            """,
            (
                order_id,
                UUID(customer_id),
                total,
                currency,
                str(uuid4()),
                hashlib.sha256(f"pay:{order_id}".encode()).digest(),
                created_at + timedelta(minutes=1),
            ),
        )
    if with_delivery_audit and status == "delivered":
        db.execute(
            """
            insert into public.audit_logs (actor_id, actor_type, action, resource, metadata, created_at)
            values (null, 'admin', 'order.fulfilment_updated', 'public.orders', %s::jsonb, %s)
            """,
            (
                json.dumps({"order_id": order_id, "previous_status": "shipped", "new_status": "delivered"}),
                delivered_at,
            ),
        )
    db.commit()
    return order_id, product_id


def _call_settle_service(actor_id: str, decision_id: str) -> tuple[int, dict]:
    async def _inner():
        async with await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"]) as conn:
            try:
                async with conn.cursor() as cur:
                    res = await refunds_service.settle_refund(
                        cur,
                        actor_id=UUID(actor_id),
                        refund_decision_id=UUID(decision_id),
                    )
                await conn.commit()
                return 200, res
            except HTTPException as exc:
                await conn.rollback()
                return exc.status_code, {"detail": exc.detail}

    return _run(_inner())


@pytest.mark.parametrize(
    ("currency", "amount"),
    [
        ("INR", Decimal("500.00")),
        ("USD", Decimal("50.00")),
    ],
)
def test_internally_approved_inr_and_usd_cancel_and_return_settle_automatically(
    client, db, refund_accounts, currency, amount
):
    cust_a, headers_a = refund_accounts["customer_a"]

    # 1. Paid confirmed cancellation <= threshold settles automatically
    cancel_oid, cancel_pid = _seed_paid_order(
        db, customer_id=cust_a, status="confirmed", total=amount, currency=currency, stock=5, with_delivery_audit=False
    )
    cancel_resp = client.post(
        f"/orders/{cancel_oid}/cancel",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Auto settle test"},
    )
    assert cancel_resp.status_code == 200, cancel_resp.text
    c_body = cancel_resp.json()
    assert c_body["order"]["status"] == "refunded"
    assert c_body["stock_restored"] is True
    assert c_body["refund_decision"]["disposition"] == "internally_approved"
    assert c_body["refund_decision"]["settlement"] == "settled"
    assert c_body["refund_decision"]["settled_at"] is not None
    assert c_body["refund_decision"]["settlement_ref"].startswith("SIM-REF-")
    assert db.execute("select stock from public.products where id = %s", (cancel_pid,)).fetchone()[0] == 6

    # 2. Delivered return <= threshold settles automatically WITHOUT incrementing stock
    ret_oid, ret_pid = _seed_paid_order(
        db, customer_id=cust_a, status="delivered", total=amount, currency=currency, stock=7
    )
    ret_resp = client.post(
        f"/orders/{ret_oid}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Auto settle return"},
    )
    assert ret_resp.status_code == 201, ret_resp.text
    r_body = ret_resp.json()
    assert r_body["order"]["status"] == "refunded"
    assert r_body["return_request"]["status"] == "completed"
    assert r_body["return_request"]["inventory_disposition"] == "pending_inspection"
    assert r_body["refund_decision"]["disposition"] == "internally_approved"
    assert r_body["refund_decision"]["settlement"] == "settled"
    assert r_body["refund_decision"]["settled_at"] is not None
    assert r_body["refund_decision"]["settlement_ref"].startswith("SIM-REF-")
    # Inventory must NOT be incremented during return or settlement (PD-07)
    assert db.execute("select stock from public.products where id = %s", (ret_pid,)).fetchone()[0] == 7


@pytest.mark.parametrize(
    ("currency", "amount"),
    [
        ("INR", Decimal("650.00")),
        ("USD", Decimal("75.00")),
    ],
)
def test_admin_approved_inr_and_usd_cancel_and_return_via_escalation_approve(
    client, db, refund_accounts, currency, amount
):
    cust_a, headers_a = refund_accounts["customer_a"]
    _, headers_admin = refund_accounts["admin"]

    # A. Paid cancellation > threshold -> escalation -> admin approve -> settled + refunded
    cancel_oid, cancel_pid = _seed_paid_order(
        db, customer_id=cust_a, status="confirmed", total=amount, currency=currency, stock=4, with_delivery_audit=False
    )
    c_resp = client.post(
        f"/orders/{cancel_oid}/cancel",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Above limit cancel"},
    )
    assert c_resp.status_code == 200, c_resp.text
    c_body = c_resp.json()
    assert c_body["order"]["status"] == "cancelled"
    assert c_body["refund_decision"]["disposition"] == "pending_review"
    assert c_body["refund_decision"]["settlement"] == "not_settled"
    c_esc_id = c_body["refund_decision"]["escalation_id"]
    c_dec_id = c_body["refund_decision"]["id"]

    # Pending-review decision cannot settle before admin approval
    pre_status, _ = _call_settle_service(refund_accounts["admin"][0], c_dec_id)
    assert pre_status == 409

    # Queue visibility & paid cancellation safeguard (reject not in actions)
    queue_resp = client.get("/admin/escalations?status=pending&limit=50", headers=headers_admin)
    assert queue_resp.status_code == 200, queue_resp.text
    items = {item["id"]: item for item in queue_resp.json()["items"]}
    assert c_esc_id in items
    assert items[c_esc_id]["scope"] == "commerce"
    assert items[c_esc_id]["actions"] == ["approve"]

    # Paid cancellation rejection safeguard: POST /reject -> 409
    rej_cancel = client.post(
        f"/admin/escalations/{c_esc_id}/reject",
        headers=headers_admin,
        json={
            "expected_fingerprint": client.get(f"/admin/escalations/{c_esc_id}", headers=headers_admin).json()["proposal"]["fingerprint"],
            "client_request_id": str(uuid4()),
            "reason": "Attempted unsafe rejection",
        },
    )
    assert rej_cancel.status_code == 409, rej_cancel.text

    detail = client.get(f"/admin/escalations/{c_esc_id}", headers=headers_admin).json()
    fp = detail["proposal"]["fingerprint"]
    approve_key = str(uuid4())
    app_resp = client.post(
        f"/admin/escalations/{c_esc_id}/approve",
        headers=headers_admin,
        json={"expected_fingerprint": fp, "client_request_id": approve_key},
    )
    assert app_resp.status_code == 200, app_resp.text
    a_body = app_resp.json()
    assert a_body["outcome"] == "approved"
    assert a_body["refund"]["disposition"] == "internally_approved"
    assert a_body["refund"]["currency"] == currency
    assert a_body["refund"]["settlement"] == "settled"
    assert a_body["refund"]["settled_at"] is not None
    assert a_body["refund"]["settlement_ref"].startswith("SIM-REF-")
    assert db.execute("select status::text from public.orders where id = %s", (cancel_oid,)).fetchone()[0] == "refunded"
    assert db.execute("select stock from public.products where id = %s", (cancel_pid,)).fetchone()[0] == 5

    # Duplicate approval with different key -> 409 terminal, no duplicate settlement
    dup_app = client.post(
        f"/admin/escalations/{c_esc_id}/approve",
        headers=headers_admin,
        json={"expected_fingerprint": fp, "client_request_id": str(uuid4())},
    )
    assert dup_app.status_code == 409

    # Same-key replay -> 200 replayed=True, identical settlement_ref
    replay_app = client.post(
        f"/admin/escalations/{c_esc_id}/approve",
        headers=headers_admin,
        json={"expected_fingerprint": fp, "client_request_id": approve_key},
    )
    assert replay_app.status_code == 200
    assert replay_app.json()["replayed"] is True
    assert replay_app.json()["refund"]["settlement_ref"] == a_body["refund"]["settlement_ref"]

    # B. Delivered return > threshold -> escalation -> admin approve -> settled + refunded (stock unchanged)
    ret_oid, ret_pid = _seed_paid_order(
        db, customer_id=cust_a, status="delivered", total=amount, currency=currency, stock=9
    )
    r_resp = client.post(
        f"/orders/{ret_oid}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Above limit return"},
    )
    assert r_resp.status_code == 201, r_resp.text
    r_esc_id = r_resp.json()["refund_decision"]["escalation_id"]
    r_detail = client.get(f"/admin/escalations/{r_esc_id}", headers=headers_admin).json()
    assert set(r_detail["review"]["actions"]) == {"approve", "reject"}

    r_app = client.post(
        f"/admin/escalations/{r_esc_id}/approve",
        headers=headers_admin,
        json={"expected_fingerprint": r_detail["proposal"]["fingerprint"], "client_request_id": str(uuid4())},
    )
    assert r_app.status_code == 200, r_app.text
    assert r_app.json()["refund"]["settlement"] == "settled"
    assert db.execute("select status::text from public.orders where id = %s", (ret_oid,)).fetchone()[0] == "refunded"
    assert db.execute("select status from public.returns where order_id = %s", (ret_oid,)).fetchone()[0] == "completed"
    assert db.execute("select stock from public.products where id = %s", (ret_pid,)).fetchone()[0] == 9


def test_return_escalation_rejection_preserved_and_foreign_auth_blocked(client, db, refund_accounts):
    cust_a, headers_a = refund_accounts["customer_a"]
    cust_b, _ = refund_accounts["customer_b"]
    admin_id, headers_admin = refund_accounts["admin"]

    ret_oid, _ = _seed_paid_order(
        db, customer_id=cust_a, status="delivered", total=Decimal("800.00"), currency="INR"
    )
    r_resp = client.post(
        f"/orders/{ret_oid}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Return to reject"},
    )
    assert r_resp.status_code == 201
    r_esc_id = r_resp.json()["refund_decision"]["escalation_id"]
    r_dec_id = r_resp.json()["refund_decision"]["id"]

    # Foreign customer cannot settle or access admin escalations
    assert client.get("/admin/escalations", headers=refund_accounts["customer_b"][1]).status_code == 403
    assert _call_settle_service(cust_b, r_dec_id)[0] == 403

    fp = client.get(f"/admin/escalations/{r_esc_id}", headers=headers_admin).json()["proposal"]["fingerprint"]
    rej_resp = client.post(
        f"/admin/escalations/{r_esc_id}/reject",
        headers=headers_admin,
        json={"expected_fingerprint": fp, "client_request_id": str(uuid4()), "reason": "Return policy not met"},
    )
    assert rej_resp.status_code == 200, rej_resp.text
    assert rej_resp.json()["outcome"] == "rejected"
    assert db.execute("select status from public.returns where order_id = %s", (ret_oid,)).fetchone()[0] == "rejected"
    assert db.execute("select status::text from public.orders where id = %s", (ret_oid,)).fetchone()[0] == "delivered"

    # Rejected decision cannot settle
    assert _call_settle_service(admin_id, r_dec_id)[0] == 409


def test_historical_partial_refund_compatibility_and_cumulative_cap_and_currency_mismatch(
    db, refund_accounts
):
    cust_a, _ = refund_accounts["customer_a"]
    admin_id, _ = refund_accounts["admin"]

    # 1. Partial settlement does NOT mark order refunded
    oid_partial, _ = _seed_paid_order(
        db, customer_id=cust_a, status="delivered", total=Decimal("100.00"), currency="USD"
    )
    pay_id = db.execute("select id::text from public.payments where order_id = %s", (oid_partial,)).fetchone()[0]
    ret_id = str(uuid4())
    db.execute(
        """
        insert into public.returns (
            id, order_id, customer_id, reason, status, inventory_disposition,
            client_request_id, request_fingerprint
        )
        values (%s, %s, %s, 'Partial return', 'requested', 'pending_inspection', %s, %s)
        """,
        (ret_id, oid_partial, UUID(cust_a), str(uuid4()), hashlib.sha256(b"p1").digest()),
    )
    dec_partial = db.execute(
        """
        insert into shoppilot_ticket.refund_decisions (
            order_id, source_type, payment_id, origin, currency, requested_scope,
            calculated_amount, disposition, reason, reserved_amount, settlement
        )
        values (%s, 'order_return', %s, 'synthetic', 'USD', 'whole_order', 40.00, 'internally_approved', 'within_limit', 40.00, 'not_settled')
        returning id::text
        """,
        (oid_partial, pay_id),
    ).fetchone()[0]
    db.commit()

    code, res = _call_settle_service(admin_id, dec_partial)
    assert code == 200, res
    assert res["settlement"] == "settled"
    assert res["order_status"] == "delivered"
    assert res["cumulative_settled"] == Decimal("40.00")

    # 2. Cumulative refund exceeding paid amount is rejected
    oid_exceed, _ = _seed_paid_order(
        db, customer_id=cust_a, status="delivered", total=Decimal("100.00"), currency="USD"
    )
    pay_exceed = db.execute("select id::text from public.payments where order_id = %s", (oid_exceed,)).fetchone()[0]
    db.execute(
        """
        insert into shoppilot_ticket.order_facts (
            order_id, revision, origin, source_ref, currency, payment_state, payment_ref,
            settled_amount, completed_external_refunds, external_reservations
        )
        values (%s, 1, 'synthetic', %s, 'USD', 'settled', 'ext-pay-ex', 100.00, 50.00, 0.00)
        """,
        (oid_exceed, f"src-{uuid4()}"),
    )
    db.execute(
        """
        insert into public.returns (
            order_id, customer_id, reason, status, inventory_disposition,
            client_request_id, request_fingerprint
        )
        values (%s, %s, 'Exceeds cap', 'requested', 'pending_inspection', %s, %s)
        """,
        (oid_exceed, UUID(cust_a), str(uuid4()), hashlib.sha256(b"ex").digest()),
    )
    dec_exceed = db.execute(
        """
        insert into shoppilot_ticket.refund_decisions (
            order_id, source_type, payment_id, origin, currency, requested_scope,
            calculated_amount, disposition, reason, reserved_amount, settlement
        )
        values (%s, 'order_return', %s, 'synthetic', 'USD', 'whole_order', 70.00, 'internally_approved', 'human_approved', 70.00, 'not_settled')
        returning id::text
        """,
        (oid_exceed, pay_exceed),
    ).fetchone()[0]
    db.commit()
    assert _call_settle_service(admin_id, dec_exceed)[0] == 409
    db.execute(
        "update shoppilot_ticket.refund_decisions set disposition = 'rejected', reason = 'ineligible', reserved_amount = 0 where id = %s",
        (dec_exceed,),
    )
    db.commit()

    # 3. Historical partial external refund + remaining decision -> transitions to refunded
    oid_hist, _ = _seed_paid_order(
        db, customer_id=cust_a, status="delivered", total=Decimal("100.00"), currency="USD"
    )
    pay_hist = db.execute("select id::text from public.payments where order_id = %s", (oid_hist,)).fetchone()[0]
    db.execute(
        """
        insert into shoppilot_ticket.order_facts (
            order_id, revision, origin, source_ref, currency, payment_state, payment_ref,
            settled_amount, completed_external_refunds, external_reservations
        )
        values (%s, 1, 'synthetic', %s, 'USD', 'settled', 'ext-pay', 100.00, 30.00, 0.00)
        """,
        (oid_hist, f"src-{uuid4()}"),
    )
    db.execute(
        """
        insert into public.returns (
            order_id, customer_id, reason, status, inventory_disposition,
            client_request_id, request_fingerprint
        )
        values (%s, %s, 'Remaining historical', 'requested', 'pending_inspection', %s, %s)
        """,
        (oid_hist, UUID(cust_a), str(uuid4()), hashlib.sha256(b"p2").digest()),
    )
    dec_hist = db.execute(
        """
        insert into shoppilot_ticket.refund_decisions (
            order_id, source_type, payment_id, origin, currency, requested_scope,
            calculated_amount, disposition, reason, reserved_amount, settlement
        )
        values (%s, 'order_return', %s, 'synthetic', 'USD', 'whole_order', 70.00, 'internally_approved', 'human_approved', 70.00, 'not_settled')
        returning id::text
        """,
        (oid_hist, pay_hist),
    ).fetchone()[0]
    db.commit()

    code_h, res_h = _call_settle_service(admin_id, dec_hist)
    assert code_h == 200, res_h
    assert res_h["order_status"] == "refunded"
    assert res_h["cumulative_settled"] == Decimal("100.00")

    # 4. Missing payment evidence rejected
    oid_unpaid, _ = _seed_paid_order(
        db, customer_id=cust_a, status="cancelled", total=Decimal("200.00"), currency="INR", with_payment=False
    )
    fake_pay = str(uuid4())
    # Create a failed payment to satisfy FK while failing succeeded payment check
    db.execute(
        """
        insert into public.payments (
            id, order_id, customer_id, amount, currency, status, failure_reason,
            client_request_id, request_fingerprint
        )
        values (%s, %s, %s, 200.00, 'INR', 'failed', 'declined', %s, %s)
        """,
        (fake_pay, oid_unpaid, UUID(cust_a), str(uuid4()), hashlib.sha256(b"fail").digest()),
    )
    dec_unpaid = db.execute(
        """
        insert into shoppilot_ticket.refund_decisions (
            order_id, source_type, payment_id, origin, currency, requested_scope,
            calculated_amount, disposition, reason, reserved_amount, settlement
        )
        values (%s, 'order_cancellation', %s, 'synthetic', 'INR', 'whole_order', 200.00, 'internally_approved', 'within_limit', 200.00, 'not_settled')
        returning id::text
        """,
        (oid_unpaid, fake_pay),
    ).fetchone()[0]
    db.commit()
    assert _call_settle_service(admin_id, dec_unpaid)[0] == 409

    # 5. Currency mismatch between order_facts and order rejected
    oid_curr, _ = _seed_paid_order(
        db, customer_id=cust_a, status="cancelled", total=Decimal("200.00"), currency="INR", with_payment=False
    )
    pay_inr = str(uuid4())
    db.execute(
        """
        insert into public.payments (
            id, order_id, customer_id, amount, currency, status,
            client_request_id, request_fingerprint
        )
        values (%s, %s, %s, 200.00, 'INR', 'succeeded', %s, %s)
        """,
        (pay_inr, oid_curr, UUID(cust_a), str(uuid4()), hashlib.sha256(b"inr").digest()),
    )
    db.execute(
        """
        insert into shoppilot_ticket.order_facts (
            order_id, revision, origin, source_ref, currency, payment_state, payment_ref,
            settled_amount, completed_external_refunds, external_reservations
        )
        values (%s, 1, 'synthetic', %s, 'USD', 'settled', 'ext-usd', 200.00, 0.00, 0.00)
        """,
        (oid_curr, f"src-{uuid4()}"),
    )
    dec_curr = db.execute(
        """
        insert into shoppilot_ticket.refund_decisions (
            order_id, source_type, payment_id, origin, currency, requested_scope,
            calculated_amount, disposition, reason, reserved_amount, settlement
        )
        values (%s, 'order_cancellation', %s, 'synthetic', 'INR', 'whole_order', 200.00, 'internally_approved', 'within_limit', 200.00, 'not_settled')
        returning id::text
        """,
        (oid_curr, pay_inr),
    ).fetchone()[0]
    db.commit()
    assert _call_settle_service(admin_id, dec_curr)[0] == 409


def test_idempotency_concurrency_and_recovery_and_rollback(client, db, refund_accounts):
    cust_a, headers_a = refund_accounts["customer_a"]
    admin_id, headers_admin = refund_accounts["admin"]

    # 1. Concurrent settle_refund calls on same decision -> 1 commits, 1 replays, 1 audit log
    oid_conc, _ = _seed_paid_order(
        db, customer_id=cust_a, status="cancelled", total=Decimal("300.00"), currency="INR", with_delivery_audit=False
    )
    pay_id = db.execute("select id::text from public.payments where order_id = %s", (oid_conc,)).fetchone()[0]
    dec_id = db.execute(
        """
        insert into shoppilot_ticket.refund_decisions (
            order_id, source_type, payment_id, origin, currency, requested_scope,
            calculated_amount, disposition, reason, reserved_amount, settlement
        )
        values (%s, 'order_cancellation', %s, 'synthetic', 'INR', 'whole_order', 300.00, 'internally_approved', 'within_limit', 300.00, 'failed')
        returning id::text
        """,
        (oid_conc, pay_id),
    ).fetchone()[0]
    db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_call_settle_service, admin_id, dec_id)
        f2 = pool.submit(_call_settle_service, admin_id, dec_id)
        r1, r2 = f1.result(), f2.result()

    assert r1[0] == 200 and r2[0] == 200
    assert sorted([r1[1]["replayed"], r2[1]["replayed"]]) == [False, True]
    assert r1[1]["settlement_ref"] == r2[1]["settlement_ref"]
    assert db.execute(
        "select count(*) from public.audit_logs where action = 'refund.settled' and metadata->>'decision_id' = %s",
        (dec_id,),
    ).fetchone()[0] == 1

    # 2. Concurrent admin escalation approvals -> 1 succeeds (200), 1 gets 409 terminal
    oid_esc, _ = _seed_paid_order(
        db, customer_id=cust_a, status="confirmed", total=Decimal("700.00"), currency="INR", with_delivery_audit=False
    )
    c_resp = client.post(
        f"/orders/{oid_esc}/cancel",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Concurrent approve"},
    )
    assert c_resp.status_code == 200
    esc_id = c_resp.json()["refund_decision"]["escalation_id"]
    fp = client.get(f"/admin/escalations/{esc_id}", headers=headers_admin).json()["proposal"]["fingerprint"]

    def _approve_once():
        return client.post(
            f"/admin/escalations/{esc_id}/approve",
            headers=headers_admin,
            json={"expected_fingerprint": fp, "client_request_id": str(uuid4())},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        a1, a2 = pool.submit(_approve_once).result(), pool.submit(_approve_once).result()

    assert sorted([a1.status_code, a2.status_code]) == [200, 409], (a1.text, a2.text)

    # 3. Transaction rollback leaves zero committed settlement or audit rows
    oid_rb, _ = _seed_paid_order(
        db, customer_id=cust_a, status="cancelled", total=Decimal("250.00"), currency="INR", with_delivery_audit=False
    )
    pay_rb = db.execute("select id::text from public.payments where order_id = %s", (oid_rb,)).fetchone()[0]
    dec_rb = db.execute(
        """
        insert into shoppilot_ticket.refund_decisions (
            order_id, source_type, payment_id, origin, currency, requested_scope,
            calculated_amount, disposition, reason, reserved_amount, settlement
        )
        values (%s, 'order_cancellation', %s, 'synthetic', 'INR', 'whole_order', 250.00, 'internally_approved', 'within_limit', 250.00, 'pending_settlement')
        returning id::text
        """,
        (oid_rb, pay_rb),
    ).fetchone()[0]
    db.commit()

    async def _rollback_test():
        async with await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"]) as conn:
            async with conn.cursor() as cur:
                res = await refunds_service.settle_refund(
                    cur, actor_id=UUID(admin_id), refund_decision_id=UUID(dec_rb)
                )
                assert res["settlement"] == "settled"
            await conn.rollback()

    _run(_rollback_test())
    assert db.execute(
        "select settlement, settled_at, settlement_ref from shoppilot_ticket.refund_decisions where id = %s",
        (dec_rb,),
    ).fetchone() == ("pending_settlement", None, None)

    # 4. Recovery via reconcile_unsettled_refunds settles pending_settlement decision
    async def _recover_test():
        async with await psycopg.AsyncConnection.connect(os.environ["DATABASE_URL"]) as conn:
            async with conn.cursor() as cur:
                rows = await refunds_service.reconcile_unsettled_refunds(cur, actor_id=UUID(admin_id), limit=50)
            await conn.commit()
            return rows

    recovered = _run(_recover_test())
    assert any(str(r["refund_decision_id"]) == dec_rb and r["settlement"] == "settled" for r in recovered)
    assert db.execute("select status::text from public.orders where id = %s", (oid_rb,)).fetchone()[0] == "refunded"


def test_cross_workflow_concurrent_initiate_order_return_vs_evaluate_return_refund(
    client, db, refund_accounts
):
    """Exercise both execution orders between initiate_order_return and evaluate_return_refund."""
    cust_a, headers_a = refund_accounts["customer_a"]
    now = datetime.now(timezone.utc)
    was_synthetic = db.execute("select shoppilot_ticket.synthetic_enabled()").fetchone()[0]
    if not was_synthetic:
        db.execute(
            "select shoppilot_ticket.enable_synthetic(%s, 'T-25.3 cross-workflow test')",
            (os.environ["TEST_STACK_ID"],),
        )
        db.commit()

    created_policy_id: str | None = None
    created_orders: list[str] = []

    def _setup_ticket_and_facts(amount: Decimal):
        nonlocal created_policy_id
        oid, pid = _seed_paid_order(db, customer_id=cust_a, status="delivered", total=amount, currency="INR")
        created_orders.append(oid)
        created_at = now - timedelta(days=30)
        db.execute("update public.orders set created_at = %s where id = %s", (created_at, oid))
        delivered_at = db.execute(
            "select created_at from public.audit_logs where action = 'order.fulfilment_updated' and metadata->>'order_id' = %s",
            (oid,),
        ).fetchone()[0]
        policy_id = str(uuid4())
        db.execute(
            """
            insert into shoppilot_ticket.return_policies (
                id, origin, currency, version, effective_from, effective_until,
                window_days, eligible_status, scope, exclude_final_sale,
                require_condition, require_packaging, include_tax, include_shipping,
                auto_approval_limit, timezone_name, approval_ref, approval_digest
            )
            values (
                %s, 'synthetic', 'INR', 999, %s, %s, 30, 'delivered', 'whole_order',
                true, false, false, true, true, 500.00, 'UTC', 't25-3-test', %s
            )
            on conflict (origin, currency, version) do nothing
            """,
            (policy_id, now - timedelta(days=31), now - timedelta(days=29), b"\xab" * 32),
        )
        policy_id = db.execute(
            "select id::text from shoppilot_ticket.return_policies where origin = 'synthetic' and currency = 'INR' and version = 999"
        ).fetchone()[0]
        created_policy_id = policy_id
        digest_row = db.execute("select shoppilot_ticket.order_items_identity(%s)", (oid,)).fetchone()[0]
        db.execute(
            """
            insert into shoppilot_ticket.order_facts (
                order_id, revision, origin, source_ref, policy_id, purchased_at, delivered_at,
                delivery_source, delivery_event_ref,
                item_count, item_digest, any_final_sale, condition_ok, packaging_ok, inspection_ref,
                prior_return_count, return_history_ref,
                currency, payment_state, payment_ref, settled_amount,
                gross_merchandise, discount, tax, shipping, completed_external_refunds,
                external_reservations, ledger_complete_at, ledger_ref, conflicting
            )
            values (
                %s, 1, 'synthetic', %s, %s, %s, %s,
                'synthetic', 'deliv-ref',
                %s, decode(%s, 'hex'), false, true, true, 'insp-ref',
                0, 'ret-hist-ref',
                'INR', 'settled', 'pay-ref', %s, %s, 0.00, 0.00, 0.00,
                0.00, 0.00, %s, 'ledger-ref', false
            )
            """,
            (
                oid,
                f"src-{uuid4()}",
                policy_id,
                created_at,
                delivered_at,
                int(digest_row["count"]),
                digest_row["digest"],
                amount,
                amount,
                now - timedelta(minutes=5),
            ),
        )
        db.commit()
        return oid, policy_id

    try:
        # Order 1: initiate_order_return (above limit -> pending_review) commits first -> evaluate_return_refund must see already_reserved
        oid_1, _ = _setup_ticket_and_facts(Decimal("800.00"))
        r1 = client.post(
            f"/orders/{oid_1}/returns",
            headers=headers_a,
            json={"client_request_id": str(uuid4()), "reason": "Cross workflow order 1"},
        )
        assert r1.status_code == 201, r1.text
        eval_1 = db.execute(
            "select shoppilot_ticket.evaluate_return_refund(%s, clock_timestamp())", (oid_1,)
        ).fetchone()[0]
        assert eval_1["finance_reason"] == "already_reserved", eval_1

        # Order 2: evaluate_return_refund + ticket refund decision commits first -> initiate_order_return must reject (409)
        oid_2, policy_2 = _setup_ticket_and_facts(Decimal("800.00"))
        eval_2 = db.execute(
            "select shoppilot_ticket.evaluate_return_refund(%s, clock_timestamp())", (oid_2,)
        ).fetchone()[0]
        assert eval_2["eligibility"] == "eligible" and eval_2["finance_reason"] is None, eval_2

        tid = db.execute(
            "insert into public.tickets (customer_id, order_id, subject) values (%s, %s, 'Ticket refund') returning id::text",
            (UUID(cust_a), oid_2),
        ).fetchone()[0]
        jid = db.execute(
            "insert into shoppilot_ticket.jobs (ticket_id, generation, source, status) values (%s, 1, 'created', 'queued') returning id::text",
            (tid,),
        ).fetchone()[0]
        mid = db.execute(
            "insert into public.ticket_messages (ticket_id, sender_type, sender_id, content) values (%s, 'customer', %s, 'I confirm') returning id::text",
            (tid, UUID(cust_a)),
        ).fetchone()[0]
        db.execute(
            """
            insert into shoppilot_ticket.refund_decisions (
                ticket_id, job_id, order_id, facts_revision, policy_id, confirmation_message_id,
                origin, currency, requested_scope, calculated_amount, disposition, reason, reserved_amount, settlement
            )
            values (%s, %s, %s, 1, %s, %s, 'synthetic', 'INR', 'whole_order', 800.00, 'pending_review', 'above_limit', 0.00, 'not_settled')
            """,
            (tid, jid, oid_2, policy_2, mid),
        )
        db.commit()

        r2 = client.post(
            f"/orders/{oid_2}/returns",
            headers=headers_a,
            json={"client_request_id": str(uuid4()), "reason": "Cross workflow order 2"},
        )
        assert r2.status_code == 409, r2.text
        assert db.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (oid_2,)).fetchone()[0] == 1
    finally:
        db.rollback()
        if created_orders:
            order_uuids = [UUID(o) for o in created_orders]
            db.execute("delete from public.returns where order_id = any(%s)", (order_uuids,))
            db.execute(
                "delete from public.escalations where refund_decision_id in (select id from shoppilot_ticket.refund_decisions where order_id = any(%s))",
                (order_uuids,),
            )
            db.execute("delete from shoppilot_ticket.refund_decisions where order_id = any(%s)", (order_uuids,))
            db.execute("alter table shoppilot_ticket.order_facts disable trigger order_facts_immutable")
            db.execute("delete from shoppilot_ticket.order_facts where order_id = any(%s)", (order_uuids,))
            db.execute("alter table shoppilot_ticket.order_facts enable trigger order_facts_immutable")
        if created_policy_id is not None:
            db.execute("alter table shoppilot_ticket.return_policies disable trigger return_policies_immutable")
            db.execute("delete from shoppilot_ticket.return_policies where id = %s", (created_policy_id,))
            db.execute("alter table shoppilot_ticket.return_policies enable trigger return_policies_immutable")
        if not was_synthetic:
            db.execute("delete from shoppilot_ticket.synthetic_activation")
        db.commit()


def test_admin_reconcile_refunds_recovers_not_settled_pending_and_failed_and_skips_tickets(
    client, db, refund_accounts
):
    cust_a, headers_a = refund_accounts["customer_a"]
    _, headers_admin = refund_accounts["admin"]

    # Customer cannot invoke admin refund reconciliation
    assert (
        client.post("/admin/refunds/reconcile", headers=headers_a, json={"limit": 10}).status_code
        == 403
    )

    # Create three direct-commerce approved decisions in not_settled, pending_settlement, and failed states
    oids = []
    decs = []
    for state in ("not_settled", "pending_settlement", "failed"):
        oid, _ = _seed_paid_order(
            db,
            customer_id=cust_a,
            status="cancelled",
            total=Decimal("250.00"),
            currency="INR",
            stock=5,
            with_delivery_audit=False,
        )
        oids.append(oid)
        pay_id = db.execute(
            "select id::text from public.payments where order_id = %s and status = 'succeeded' limit 1",
            (oid,),
        ).fetchone()[0]
        dec_id = db.execute(
            """
            insert into shoppilot_ticket.refund_decisions (
                order_id, payment_id, source_type, origin, currency, requested_scope,
                calculated_amount, disposition, reason, reserved_amount, settlement
            )
            values (%s, %s, 'order_cancellation', 'synthetic', 'INR', 'whole_order', 250.00, 'internally_approved', 'within_limit', 250.00, %s)
            returning id::text
            """,
            (oid, pay_id, state),
        ).fetchone()[0]
        decs.append(dec_id)

    # Also create a ticket-based approved unsettled refund that MUST NOT be settled by T-25.5 recovery
    now = datetime.now(timezone.utc)
    t_oid, _ = _seed_paid_order(
        db, customer_id=cust_a, status="delivered", total=Decimal("40.00"), currency="USD", stock=5
    )
    t_created = now - timedelta(days=2)
    db.execute("update public.orders set created_at = %s where id = %s", (t_created, t_oid))
    t_delivered = db.execute(
        "select created_at from public.audit_logs where action = 'order.fulfilment_updated' and metadata->>'order_id' = %s",
        (t_oid,),
    ).fetchone()[0]
    pol_id = str(uuid4())
    db.execute(
        """
        insert into shoppilot_ticket.return_policies (
            id, origin, currency, version, effective_from, effective_until,
            window_days, eligible_status, scope, exclude_final_sale,
            require_condition, require_packaging, include_tax, include_shipping,
            auto_approval_limit, timezone_name, approval_ref, approval_digest
        )
        values (
            %s, 'synthetic', 'USD', 998, %s, %s, 30, 'delivered', 'whole_order',
            true, false, false, true, true, 50.00, 'UTC', 't25-5-test', %s
        )
        """,
        (pol_id, now - timedelta(days=3), now - timedelta(days=1), b"\xcd" * 32),
    )
    tid = db.execute(
        "insert into public.tickets (customer_id, order_id, subject, status) values (%s, %s, 'Ticket refund', 'escalated') returning id::text",
        (cust_a, t_oid),
    ).fetchone()[0]
    jid = db.execute(
        "insert into shoppilot_ticket.jobs (ticket_id, generation, source, status) values (%s, 1, 'created', 'queued') returning id::text",
        (tid,),
    ).fetchone()[0]
    mid = db.execute(
        "insert into public.ticket_messages (ticket_id, sender_type, sender_id, content) values (%s, 'customer', %s, 'Please refund') returning id::text",
        (tid, UUID(cust_a)),
    ).fetchone()[0]
    digest_row = db.execute("select shoppilot_ticket.order_items_identity(%s)", (t_oid,)).fetchone()[0]
    db.execute(
        """
        insert into shoppilot_ticket.order_facts (
            order_id, revision, origin, source_ref, policy_id, purchased_at, delivered_at,
            delivery_source, delivery_event_ref,
            item_count, item_digest, any_final_sale, condition_ok, packaging_ok, inspection_ref,
            prior_return_count, return_history_ref,
            currency, payment_state, payment_ref, settled_amount,
            gross_merchandise, discount, tax, shipping, completed_external_refunds,
            external_reservations, ledger_complete_at, ledger_ref, conflicting
        )
        values (
            %s, 1, 'synthetic', %s, %s, %s, %s,
            'synthetic', 'deliv-ref',
            %s, decode(%s, 'hex'), false, true, true, 'insp-ref',
            0, 'ret-hist-ref',
            'USD', 'settled', 'pay-ref', 40.00, 40.00, 0.00, 0.00, 0.00,
            0.00, 0.00, %s, 'ledger-ref', false
        )
        """,
        (t_oid, f"src-{uuid4()}", pol_id, t_created, t_delivered, int(digest_row["count"]), digest_row["digest"], now - timedelta(minutes=5)),
    )
    t_dec_id = db.execute(
        """
        insert into shoppilot_ticket.refund_decisions (
            ticket_id, job_id, order_id, facts_revision, policy_id, confirmation_message_id,
            origin, currency, requested_scope, calculated_amount, disposition, reason, reserved_amount, settlement
        )
        values (%s, %s, %s, 1, %s, %s, 'synthetic', 'USD', 'whole_order', 40.00, 'internally_approved', 'within_limit', 40.00, 'not_settled')
        returning id::text
        """,
        (tid, jid, t_oid, pol_id, mid),
    ).fetchone()[0]
    db.commit()

    try:
        rec_resp = client.post("/admin/refunds/reconcile", headers=headers_admin, json={"limit": 50})
        assert rec_resp.status_code == 200, rec_resp.text
        assert rec_resp.headers.get("cache-control") == "private, no-store"
        body = rec_resp.json()
        settled_ids = {item["refund_decision_id"] for item in body["items"]}
        for dec_id in decs:
            assert dec_id in settled_ids
            row = db.execute(
                "select settlement, settled_at, settlement_ref from shoppilot_ticket.refund_decisions where id = %s",
                (dec_id,),
            ).fetchone()
            assert row[0] == "settled"
            assert row[1] is not None
            assert row[2].startswith("SIM-REF-")
        for oid in oids:
            assert db.execute("select status::text from public.orders where id = %s", (oid,)).fetchone()[0] == "refunded"

        # Ticket-based refund remains untouched
        assert t_dec_id not in settled_ids
        assert (
            db.execute(
                "select settlement from shoppilot_ticket.refund_decisions where id = %s",
                (t_dec_id,),
            ).fetchone()[0]
            == "not_settled"
        )
    finally:
        db.rollback()
        db.execute("delete from shoppilot_ticket.refund_decisions where id = %s", (t_dec_id,))
        db.execute("alter table shoppilot_ticket.order_facts disable trigger order_facts_immutable")
        db.execute("delete from shoppilot_ticket.order_facts where order_id = %s", (t_oid,))
        db.execute("alter table shoppilot_ticket.order_facts enable trigger order_facts_immutable")
        db.execute("alter table shoppilot_ticket.return_policies disable trigger return_policies_immutable")
        db.execute("delete from shoppilot_ticket.return_policies where id = %s", (pol_id,))
        db.execute("alter table shoppilot_ticket.return_policies enable trigger return_policies_immutable")
        db.commit()


def test_order_lifecycle_read_endpoint_ownership_and_no_store(client, db, refund_accounts):
    cust_a, headers_a = refund_accounts["customer_a"]
    _, headers_b = refund_accounts["customer_b"]
    _, headers_admin = refund_accounts["admin"]

    oid, _ = _seed_paid_order(
        db,
        customer_id=cust_a,
        status="confirmed",
        total=Decimal("650.00"),
        currency="INR",
        stock=5,
        with_delivery_audit=False,
    )
    cancel_resp = client.post(
        f"/orders/{oid}/cancel",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Lifecycle read test"},
    )
    assert cancel_resp.status_code == 200, cancel_resp.text

    # Customer owner gets lifecycle with no-store, no escalation_id, no request_fingerprint
    own_resp = client.get(f"/orders/{oid}/lifecycle?customer_view=true", headers=headers_a)
    assert own_resp.status_code == 200, own_resp.text
    assert own_resp.headers.get("cache-control") == "no-store"
    own_body = own_resp.json()
    assert own_body["order_id"] == oid
    assert own_body["cancellation"]["reason"] == "Lifecycle read test"
    assert len(own_body["refund_decisions"]) == 1
    assert own_body["refund_decisions"][0].get("escalation_id") is None
    assert "request_fingerprint" not in str(own_body)

    # Foreign customer gets 403/404 with no-store
    foreign_resp = client.get(f"/orders/{oid}/lifecycle?customer_view=true", headers=headers_b)
    assert foreign_resp.status_code in (403, 404)
    assert foreign_resp.headers.get("cache-control") == "no-store"

    # Admin gets lifecycle with escalation_id
    admin_resp = client.get(f"/orders/{oid}/lifecycle", headers=headers_admin)
    assert admin_resp.status_code == 200, admin_resp.text
    assert admin_resp.headers.get("cache-control") == "no-store"
    assert admin_resp.json()["refund_decisions"][0]["escalation_id"] is not None
