"""PostgreSQL integration and concurrency tests for Phase 25 (T-25.1) order cancellation."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import threading
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException

from app.services import cancellations as cancellations_service
from app.services import payments as payments_service
from tests.conftest import LOCAL_SUPABASE_URL
from tests.test_admin_overview import db  # noqa: F401


def _admin_db_url() -> str:
    url = os.environ.get("TEST_ADMIN_DATABASE_URL")
    if not url:
        pytest.skip("TEST_ADMIN_DATABASE_URL not set; requires disposable Postgres stack")
    return url


def _api_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set; requires disposable Postgres stack")
    return url


@pytest.fixture()
def cancel_accounts(db):
    key = os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    created: list[str] = []
    accounts: dict[str, tuple[str, dict[str, str]]] = {}
    with httpx.Client(base_url=LOCAL_SUPABASE_URL, headers=headers, timeout=10) as auth:
        try:
            for name, role in (
                ("customer_a", "customer"),
                ("customer_b", "customer"),
                ("admin", "admin"),
            ):
                email = f"cancel-{name}-{uuid4()}@example.test"
                password = f"Aa1!{uuid4()}"
                response = auth.post(
                    "/auth/v1/admin/users",
                    json={"email": email, "password": password, "email_confirm": True},
                )
                assert response.status_code in (200, 201), response.text
                user_id = response.json()["id"]
                created.append(user_id)
                if role != "customer":
                    db.execute("update public.profiles set role = %s where id = %s", (role, user_id))
                token_resp = auth.post(
                    "/auth/v1/token?grant_type=password",
                    json={"email": email, "password": password},
                )
                assert token_resp.status_code == 200, token_resp.text
                accounts[name] = (
                    user_id,
                    {"Authorization": f"Bearer {token_resp.json()['access_token']}"},
                )
            yield accounts
        finally:
            for user_id in created:
                db.execute(
                    """
                    delete from public.audit_logs
                    where actor_id = %s
                       or metadata->>'order_id' in (select id::text from public.orders where customer_id = %s)
                    """,
                    (user_id, user_id),
                )
                db.execute(
                    """
                    delete from public.order_cancellations
                    where order_id in (select id from public.orders where customer_id = %s)
                    """,
                    (user_id,),
                )
                db.execute(
                    """
                    delete from public.escalations
                    where refund_decision_id in (
                        select id from shoppilot_ticket.refund_decisions
                        where order_id in (select id from public.orders where customer_id = %s)
                    )
                    """,
                    (user_id,),
                )
                db.execute(
                    """
                    delete from shoppilot_ticket.refund_decisions
                    where order_id in (select id from public.orders where customer_id = %s)
                    """,
                    (user_id,),
                )
                db.execute("delete from public.payments where customer_id = %s", (user_id,))
                db.execute("delete from public.orders where customer_id = %s", (user_id,))
                auth.delete(f"/auth/v1/admin/users/{user_id}")


@pytest.fixture()
def cancel_order_factory(db):
    created_product_ids: list[UUID] = []
    created_order_ids: list[UUID] = []

    def _create(
        customer_id: str,
        *,
        status: str = "pending",
        price: str = "200.00",
        currency: str = "INR",
        quantity: int = 2,
        stock: int = 10,
        with_provenance: bool = True,
        with_succeeded_payment: bool = False,
        payment_amount: str | None = None,
        payment_currency: str | None = None,
        with_failed_payment: bool = False,
        expires_at: datetime | None | object = "default",
    ) -> tuple[str, str]:
        pid = uuid4()
        sku = f"T251-{pid.hex[:8]}"
        total = (Decimal(price) * quantity).quantize(Decimal("0.01"))
        db.execute(
            """
            INSERT INTO public.products (id, sku, name, description, price, stock, category, currency)
            VALUES (%s, %s, %s, 'T-25.1 test product', %s, %s, 'Electronics', 'INR')
            """,
            (pid, sku, f"Product {sku}", Decimal(price), stock),
        )
        created_product_ids.append(pid)

        oid = uuid4()
        if expires_at == "default":
            exp_val = datetime.now(timezone.utc) + timedelta(minutes=25)
        else:
            exp_val = expires_at
        db.execute(
            """
            INSERT INTO public.orders (id, customer_id, status, total, currency, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (oid, UUID(customer_id), status, total, currency, exp_val),
        )
        created_order_ids.append(oid)

        db.execute(
            """
            INSERT INTO public.order_items (order_id, product_id, quantity, price)
            VALUES (%s, %s, %s, %s)
            """,
            (oid, pid, quantity, Decimal(price)),
        )

        if with_provenance:
            db.execute(
                """
                INSERT INTO public.audit_logs (actor_id, actor_type, action, resource, metadata)
                VALUES (%s, 'customer', 'order.created', 'public.orders', jsonb_build_object('order_id', %s::text))
                """,
                (UUID(customer_id), str(oid)),
            )

        if with_failed_payment:
            db.execute(
                """
                INSERT INTO public.payments
                    (order_id, customer_id, amount, currency, status, failure_reason, client_request_id, request_fingerprint)
                VALUES (%s, %s, %s, %s, 'failed', 'card_declined', %s, %s)
                """,
                (oid, UUID(customer_id), total, currency, uuid4(), b"\xaa" * 32),
            )

        if with_succeeded_payment:
            p_amt = Decimal(payment_amount) if payment_amount is not None else total
            p_curr = payment_currency if payment_currency is not None else currency
            if p_curr == currency:
                db.execute(
                    """
                    INSERT INTO public.payments
                        (order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint)
                    VALUES (%s, %s, %s, %s, 'succeeded', %s, %s)
                    """,
                    (oid, UUID(customer_id), p_amt, p_curr, uuid4(), b"\xbb" * 32),
                )

        return str(oid), str(pid)

    try:
        yield _create
    finally:
        for oid in created_order_ids:
            db.execute(
                "delete from public.audit_logs where metadata->>'order_id' = %s",
                (str(oid),),
            )
            db.execute("delete from public.order_cancellations where order_id = %s", (oid,))
            db.execute(
                """
                delete from public.escalations
                where refund_decision_id in (
                    select id from shoppilot_ticket.refund_decisions where order_id = %s
                )
                """,
                (oid,),
            )
            db.execute("delete from shoppilot_ticket.refund_decisions where order_id = %s", (oid,))
            db.execute("delete from public.payments where order_id = %s", (oid,))
            db.execute("delete from public.order_items where order_id = %s", (oid,))
            db.execute("delete from public.orders where id = %s", (oid,))
        for pid in created_product_ids:
            db.execute("delete from public.products where id = %s", (pid,))


def _run_cancel_service(
    actor_id: str,
    order_id: str,
    req_id: UUID,
    reason: str | None = "changed mind",
    *,
    allow_admin: bool = False,
):
    async def _go():
        async with await psycopg.AsyncConnection.connect(_api_db_url()) as conn:
            try:
                async with conn.transaction():
                    async with conn.cursor() as cursor:
                        res, replayed = await cancellations_service.cancel_order(
                            cursor,
                            user_id=UUID(actor_id),
                            order_id=UUID(order_id),
                            client_request_id=req_id,
                            reason=reason,
                            allow_admin=allow_admin,
                        )
                        return 200, res, replayed
            except HTTPException as exc:
                return exc.status_code, {"detail": exc.detail}, False

    return asyncio.run(_go())


def _run_payment_service(customer_id: str, order_id: str, req_id: UUID):
    async def _go():
        async with await psycopg.AsyncConnection.connect(_api_db_url()) as conn:
            try:
                async with conn.transaction():
                    async with conn.cursor() as cursor:
                        res, replayed = await payments_service.simulate_payment(
                            cursor,
                            user_id=UUID(customer_id),
                            order_id=UUID(order_id),
                            outcome="succeeded",
                            client_request_id=req_id,
                        )
                        return 201 if not replayed else 200, res
            except HTTPException as exc:
                return exc.status_code, {"detail": exc.detail}

    return asyncio.run(_go())


def test_unpaid_pending_and_failed_payment_cancellations(db, client, cancel_accounts, cancel_order_factory):
    cust_a, headers_a = cancel_accounts["customer_a"]

    # 1. Unpaid pending cancellation
    oid_1, pid_1 = cancel_order_factory(cust_a, status="pending", price="250.00", quantity=2, stock=8)
    req_1 = uuid4()
    resp_1 = client.post(
        f"/orders/{oid_1}/cancel",
        headers=headers_a,
        json={"client_request_id": str(req_1), "reason": "Ordered by mistake"},
    )
    assert resp_1.status_code == 200, resp_1.text
    assert resp_1.headers.get("cache-control") == "no-store"
    body_1 = resp_1.json()
    assert body_1["order"]["status"] == "cancelled"
    assert body_1["stock_restored"] is True
    assert body_1["refund_decision"] is None
    assert body_1["replayed"] is False

    assert db.execute("select stock from public.products where id = %s", (UUID(pid_1),)).fetchone()[0] == 10
    assert db.execute("select stock_restored_at from public.orders where id = %s", (UUID(oid_1),)).fetchone()[0] is not None
    assert db.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (UUID(oid_1),)).fetchone()[0] == 0

    # 2. Cancellation after failed payment attempt (still unpaid -> no refund decision)
    oid_2, pid_2 = cancel_order_factory(
        cust_a, status="pending", price="150.00", quantity=3, stock=5, with_failed_payment=True
    )
    resp_2 = client.post(
        f"/orders/{oid_2}/cancel",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Payment failed"},
    )
    assert resp_2.status_code == 200, resp_2.text
    body_2 = resp_2.json()
    assert body_2["order"]["status"] == "cancelled"
    assert body_2["stock_restored"] is True
    assert body_2["refund_decision"] is None
    assert db.execute("select stock from public.products where id = %s", (UUID(pid_2),)).fetchone()[0] == 8
    assert db.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (UUID(oid_2),)).fetchone()[0] == 0


@pytest.mark.parametrize(
    ("currency", "price", "expected_disposition", "expected_reason", "expect_escalation"),
    [
        ("INR", "499.99", "internally_approved", "within_limit", False),
        ("INR", "500.00", "internally_approved", "within_limit", False),
        ("INR", "500.01", "pending_review", "above_limit", True),
        ("USD", "49.99", "internally_approved", "within_limit", False),
        ("USD", "50.00", "internally_approved", "within_limit", False),
        ("USD", "50.01", "pending_review", "above_limit", True),
    ],
)
def test_paid_confirmed_cancellation_thresholds_and_escalations(
    db,
    client,
    cancel_accounts,
    cancel_order_factory,
    currency,
    price,
    expected_disposition,
    expected_reason,
    expect_escalation,
):
    cust_a, headers_a = cancel_accounts["customer_a"]
    oid, pid = cancel_order_factory(
        cust_a,
        status="confirmed",
        price=price,
        currency=currency,
        quantity=1,
        stock=4,
        with_succeeded_payment=True,
    )
    req_id = uuid4()
    resp = client.post(
        f"/orders/{oid}/cancel",
        headers=headers_a,
        json={"client_request_id": str(req_id), "reason": "No longer needed"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["order"]["currency"] == currency
    assert body["stock_restored"] is True
    assert body["replayed"] is False

    rd = body["refund_decision"]
    assert rd is not None
    assert rd["currency"] == currency
    assert Decimal(rd["calculated_amount"]) == Decimal(price)
    assert rd["disposition"] == expected_disposition
    assert rd["reason"] == expected_reason
    if expected_disposition == "internally_approved":
        assert body["order"]["status"] == "refunded"
        assert rd["settlement"] == "settled"
        assert rd["settled_at"] is not None
        assert rd["settlement_ref"] is not None
        assert Decimal(rd["reserved_amount"]) == Decimal(price)
        assert rd["escalation_id"] is None
    else:
        assert body["order"]["status"] == "cancelled"
        assert rd["settlement"] == "not_settled"
        assert rd["settled_at"] is None
        assert rd["settlement_ref"] is None
        assert Decimal(rd["reserved_amount"]) == Decimal("0.00")
        assert rd["escalation_id"] is not None

    # Verify DB state: stock restored once, settlement iff auto-approved, escalation iff above threshold
    assert db.execute("select stock from public.products where id = %s", (UUID(pid),)).fetchone()[0] == 5
    db_rd = db.execute(
        "select disposition, settlement, settled_at, settlement_ref from shoppilot_ticket.refund_decisions where id = %s",
        (UUID(rd["id"]),),
    ).fetchone()
    if expected_disposition == "internally_approved":
        assert db_rd[0] == "internally_approved"
        assert db_rd[1] == "settled"
        assert db_rd[2] is not None and db_rd[3] is not None
    else:
        assert db_rd == (expected_disposition, "not_settled", None, None)

    esc_count = db.execute(
        "select count(*) from public.escalations where refund_decision_id = %s and status = 'pending' and type = 'refund_decision'",
        (UUID(rd["id"]),),
    ).fetchone()[0]
    assert esc_count == (1 if expect_escalation else 0)

    # Identical idempotent replay returns original committed result
    replay = client.post(
        f"/orders/{oid}/cancel",
        headers=headers_a,
        json={"client_request_id": str(req_id), "reason": "No longer needed"},
    )
    assert replay.status_code == 200, replay.text
    replay_body = replay.json()
    assert replay_body["replayed"] is True
    assert replay_body["refund_decision"]["id"] == rd["id"]
    assert replay_body["refund_decision"]["escalation_id"] == rd["escalation_id"]
    assert db.execute("select stock from public.products where id = %s", (UUID(pid),)).fetchone()[0] == 5

    # Conflicting replay (different reason or different order under same client_request_id) returns 409
    conflict_reason = client.post(
        f"/orders/{oid}/cancel",
        headers=headers_a,
        json={"client_request_id": str(req_id), "reason": "Different reason"},
    )
    assert conflict_reason.status_code == 409
    assert conflict_reason.headers.get("cache-control") == "no-store"

    oid_other, _ = cancel_order_factory(cust_a, status="pending", price="100.00", currency="INR", quantity=1)
    conflict_order = client.post(
        f"/orders/{oid_other}/cancel",
        headers=headers_a,
        json={"client_request_id": str(req_id), "reason": "No longer needed"},
    )
    assert conflict_order.status_code == 409
    assert db.execute("select status::text from public.orders where id = %s", (UUID(oid_other),)).fetchone()[0] == "pending"


def test_authorization_invalid_statuses_and_injected_fields(db, client, cancel_accounts, cancel_order_factory):
    cust_a, headers_a = cancel_accounts["customer_a"]
    _, headers_b = cancel_accounts["customer_b"]
    admin_id, headers_admin = cancel_accounts["admin"]

    oid_pending, _ = cancel_order_factory(cust_a, status="pending", price="100.00", quantity=1)

    # Injected fields rejected with 422
    injected = client.post(
        f"/orders/{oid_pending}/cancel",
        headers=headers_a,
        json={
            "client_request_id": str(uuid4()),
            "customer_id": cust_a,
            "refund_amount": "9999.00",
        },
    )
    assert injected.status_code == 422
    assert injected.headers.get("cache-control") == "no-store"

    # Foreign customer rejected
    foreign = client.post(
        f"/orders/{oid_pending}/cancel",
        headers=headers_b,
        json={"client_request_id": str(uuid4()), "reason": "steal"},
    )
    assert foreign.status_code in (403, 404)

    # Admin rejected at REST endpoint (customer ownership enforced)
    admin_rest = client.post(
        f"/orders/{oid_pending}/cancel",
        headers=headers_admin,
        json={"client_request_id": str(uuid4()), "reason": "admin via rest"},
    )
    assert admin_rest.status_code == 403

    # Invalid statuses rejected with 409
    for bad_status in ("processing", "shipped", "delivered", "cancelled", "refunded"):
        oid_bad, _ = cancel_order_factory(cust_a, status=bad_status, price="100.00", quantity=1)
        resp = client.post(
            f"/orders/{oid_bad}/cancel",
            headers=headers_a,
            json={"client_request_id": str(uuid4())},
        )
        assert resp.status_code == 409, (bad_status, resp.text)

    # Admin internal authorization succeeds when explicitly enabled
    status_code, body, _ = _run_cancel_service(admin_id, oid_pending, uuid4(), "admin internal", allow_admin=True)
    assert status_code == 200
    assert body["order"]["status"] == "cancelled"


def test_missing_contradictory_payment_and_legacy_provenance(db, client, cancel_accounts, cancel_order_factory):
    cust_a, headers_a = cancel_accounts["customer_a"]

    # 1. Confirmed order with NO succeeded payment -> 409 and full rollback
    oid_missing_pay, pid_1 = cancel_order_factory(
        cust_a, status="confirmed", price="200.00", quantity=2, stock=5, with_succeeded_payment=False
    )
    resp_missing = client.post(
        f"/orders/{oid_missing_pay}/cancel",
        headers=headers_a,
        json={"client_request_id": str(uuid4())},
    )
    assert resp_missing.status_code == 409
    assert db.execute("select status::text, stock_restored_at from public.orders where id = %s", (UUID(oid_missing_pay),)).fetchone() == ("confirmed", None)
    assert db.execute("select stock from public.products where id = %s", (UUID(pid_1),)).fetchone()[0] == 5

    # 2. Pending order with contradictory succeeded payment -> 409 and full rollback
    oid_contra, pid_2 = cancel_order_factory(
        cust_a, status="pending", price="200.00", quantity=2, stock=5, with_succeeded_payment=True
    )
    resp_contra = client.post(
        f"/orders/{oid_contra}/cancel",
        headers=headers_a,
        json={"client_request_id": str(uuid4())},
    )
    assert resp_contra.status_code == 409
    assert db.execute("select status::text, stock_restored_at from public.orders where id = %s", (UUID(oid_contra),)).fetchone() == ("pending", None)
    assert db.execute("select stock from public.products where id = %s", (UUID(pid_2),)).fetchone()[0] == 5

    # 3. Legacy order WITHOUT reservation provenance (no order.created audit) -> cancelled, NO stock inflation
    oid_legacy, pid_3 = cancel_order_factory(
        cust_a, status="pending", price="200.00", quantity=3, stock=5, with_provenance=False
    )
    resp_legacy = client.post(
        f"/orders/{oid_legacy}/cancel",
        headers=headers_a,
        json={"client_request_id": str(uuid4())},
    )
    assert resp_legacy.status_code == 200, resp_legacy.text
    body_legacy = resp_legacy.json()
    assert body_legacy["order"]["status"] == "cancelled"
    assert body_legacy["stock_restored"] is False
    assert db.execute("select stock from public.products where id = %s", (UUID(pid_3),)).fetchone()[0] == 5
    assert db.execute("select stock_restored_at from public.orders where id = %s", (UUID(oid_legacy),)).fetchone()[0] is None


def test_concurrent_duplicate_and_cross_order_cancellations(db, cancel_accounts, cancel_order_factory):
    cust_a, _ = cancel_accounts["customer_a"]
    oid, pid = cancel_order_factory(
        cust_a, status="confirmed", price="600.00", currency="INR", quantity=1, stock=3, with_succeeded_payment=True
    )

    # 1. Concurrent duplicate cancellations with SAME client_request_id -> 1 new + 1 replay, 1 refund decision, 1 escalation, stock +1 once
    shared_req = uuid4()
    barrier = threading.Barrier(2)

    def _dup_worker():
        barrier.wait(timeout=5)
        return _run_cancel_service(cust_a, oid, shared_req, "concurrent dup")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [f.result() for f in [pool.submit(_dup_worker), pool.submit(_dup_worker)]]

    assert sorted(r[0] for r in results) == [200, 200]
    assert sorted(r[2] for r in results) == [False, True]
    assert db.execute("select stock from public.products where id = %s", (UUID(pid),)).fetchone()[0] == 4
    assert db.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (UUID(oid),)).fetchone()[0] == 1
    assert db.execute(
        "select count(*) from public.escalations e join shoppilot_ticket.refund_decisions d on d.id = e.refund_decision_id where d.order_id = %s",
        (UUID(oid),),
    ).fetchone()[0] == 1

    # 2. Cross-order race with SAME client_request_id on two different orders -> one 200, one 409
    oid_x1, pid_x1 = cancel_order_factory(cust_a, status="pending", price="100.00", quantity=1, stock=5)
    oid_x2, pid_x2 = cancel_order_factory(cust_a, status="pending", price="100.00", quantity=1, stock=5)
    cross_req = uuid4()
    barrier_cross = threading.Barrier(2)

    def _cross_worker(target_oid: str):
        barrier_cross.wait(timeout=5)
        return _run_cancel_service(cust_a, target_oid, cross_req, "cross order")

    with ThreadPoolExecutor(max_workers=2) as pool:
        cross_results = [
            f.result()
            for f in [pool.submit(_cross_worker, oid_x1), pool.submit(_cross_worker, oid_x2)]
        ]

    assert sorted(r[0] for r in cross_results) == [200, 409]
    s1 = db.execute("select status::text from public.orders where id = %s", (UUID(oid_x1),)).fetchone()[0]
    s2 = db.execute("select status::text from public.orders where id = %s", (UUID(oid_x2),)).fetchone()[0]
    assert sorted([s1, s2]) == ["cancelled", "pending"]


def test_concurrency_payment_expiry_and_fulfilment_vs_cancellation(db, cancel_accounts, cancel_order_factory):
    cust_a, _ = cancel_accounts["customer_a"]
    admin_id, _ = cancel_accounts["admin"]

    # 1. Payment vs Cancellation on pending order
    oid_pc, pid_pc = cancel_order_factory(cust_a, status="pending", price="200.00", quantity=2, stock=5)
    b1 = threading.Barrier(2)

    def _pay_worker():
        b1.wait(timeout=5)
        return _run_payment_service(cust_a, oid_pc, uuid4())

    def _cancel_worker():
        b1.wait(timeout=5)
        return _run_cancel_service(cust_a, oid_pc, uuid4(), "race pay")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_pay = pool.submit(_pay_worker)
        f_can = pool.submit(_cancel_worker)
        pay_code, _ = f_pay.result()
        can_code, _, _ = f_can.result()

    # Exactly one succeeds first; if payment wins first, cancel still sees confirmed and cancels+refunds;
    # if cancel wins first, payment sees cancelled and fails with 409.
    assert 200 in (can_code, 200 if pay_code == 201 else 0)
    final_status = db.execute("select status::text from public.orders where id = %s", (UUID(oid_pc),)).fetchone()[0]
    if pay_code == 201 and can_code == 200:
        assert final_status == "refunded"
        assert db.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (UUID(oid_pc),)).fetchone()[0] == 1
        assert db.execute("select stock from public.products where id = %s", (UUID(pid_pc),)).fetchone()[0] == 7
    elif can_code == 200 and pay_code == 409:
        assert final_status == "cancelled"
        assert db.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (UUID(oid_pc),)).fetchone()[0] == 0
        assert db.execute("select stock from public.products where id = %s", (UUID(pid_pc),)).fetchone()[0] == 7
    else:
        pytest.fail(f"Unexpected pay/cancel race outcome: pay={pay_code}, cancel={can_code}")

    # 2. Expiry sweep vs Cancellation on expired pending order -> stock restored AT MOST ONCE
    oid_ec, pid_ec = cancel_order_factory(
        cust_a,
        status="pending",
        price="150.00",
        quantity=2,
        stock=4,
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    b2 = threading.Barrier(2)

    def _expire_worker():
        b2.wait(timeout=5)
        with psycopg.connect(_api_db_url()) as conn:
            with conn.transaction():
                return conn.execute("select public.expire_stale_pending_orders(100)").fetchone()[0]

    def _cancel_exp_worker():
        b2.wait(timeout=5)
        return _run_cancel_service(cust_a, oid_ec, uuid4(), "race expire")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_exp = pool.submit(_expire_worker)
        f_can_exp = pool.submit(_cancel_exp_worker)
        f_exp.result()
        f_can_exp.result()

    assert db.execute("select status::text from public.orders where id = %s", (UUID(oid_ec),)).fetchone()[0] == "cancelled"
    assert db.execute("select stock from public.products where id = %s", (UUID(pid_ec),)).fetchone()[0] == 6

    # 3. Admin fulfilment (confirmed -> processing) vs Cancellation -> serialized, one wins
    oid_fc, pid_fc = cancel_order_factory(
        cust_a, status="confirmed", price="300.00", quantity=1, stock=4, with_succeeded_payment=True
    )
    b3 = threading.Barrier(2)

    def _fulfil_worker():
        b3.wait(timeout=5)
        with psycopg.connect(_api_db_url()) as conn:
            try:
                with conn.transaction():
                    conn.execute(
                        "select * from public.admin_advance_order_status(%s::uuid, %s::uuid, 'processing'::public.order_status)",
                        (UUID(admin_id), UUID(oid_fc)),
                    )
                return 200
            except psycopg.errors.CheckViolation:
                return 409

    def _cancel_fulfil_worker():
        b3.wait(timeout=5)
        return _run_cancel_service(cust_a, oid_fc, uuid4(), "race fulfil")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_ful = pool.submit(_fulfil_worker)
        f_can_f = pool.submit(_cancel_fulfil_worker)
        ful_code = f_ful.result()
        can_f_code, _, _ = f_can_f.result()

    assert sorted([ful_code, can_f_code]) == [200, 409]
    if can_f_code == 200:
        assert db.execute("select status::text from public.orders where id = %s", (UUID(oid_fc),)).fetchone()[0] == "refunded"
        assert db.execute("select stock from public.products where id = %s", (UUID(pid_fc),)).fetchone()[0] == 5
    else:
        assert db.execute("select status::text from public.orders where id = %s", (UUID(oid_fc),)).fetchone()[0] == "processing"
        assert db.execute("select stock from public.products where id = %s", (UUID(pid_fc),)).fetchone()[0] == 4


def test_atomic_rollback_on_refund_or_escalation_failure(db, cancel_accounts, cancel_order_factory):
    cust_a, _ = cancel_accounts["customer_a"]
    oid, pid = cancel_order_factory(
        cust_a, status="confirmed", price="650.00", currency="INR", quantity=2, stock=4, with_succeeded_payment=True
    )

    with patch(
        "app.repositories.cancellations.insert_order_cancellation",
        side_effect=RuntimeError("simulated persistence failure"),
    ):
        with pytest.raises(RuntimeError, match="simulated persistence failure"):
            _run_cancel_service(cust_a, oid, uuid4(), "rollback probe")

    assert db.execute("select status::text, stock_restored_at from public.orders where id = %s", (UUID(oid),)).fetchone() == ("confirmed", None)
    assert db.execute("select stock from public.products where id = %s", (UUID(pid),)).fetchone()[0] == 4
    assert db.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (UUID(oid),)).fetchone()[0] == 0
    assert db.execute("select count(*) from public.order_cancellations where order_id = %s", (UUID(oid),)).fetchone()[0] == 0
    assert db.execute(
        "select count(*) from public.audit_logs where metadata->>'order_id' = %s and action in ('order.cancelled', 'refund_decision.created', 'escalation.created')",
        (oid,),
    ).fetchone()[0] == 0
