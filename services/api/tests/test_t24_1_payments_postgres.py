"""PostgreSQL integration and concurrency tests for Phase 24 (T-24.1) payments."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import threading
import time
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import app
from app.repositories import audit as audit_repository
from app.repositories import payments as payments_repository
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
def payment_accounts(db):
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
                email = f"pay-{name}-{uuid4()}@example.test"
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
                db.execute("delete from public.payments where customer_id = %s", (user_id,))
                db.execute("delete from public.orders where customer_id = %s", (user_id,))
                auth.delete(f"/auth/v1/admin/users/{user_id}")


@pytest.fixture()
def payment_order_factory(db):
    created_product_ids: list[UUID] = []
    created_order_ids: list[UUID] = []

    def _create(
        customer_id: str,
        *,
        status: str = "pending",
        price: str = "499.00",
        currency: str = "INR",
        quantity: int = 2,
        stock: int = 10,
        expires_at: datetime | None | object = "default",
        with_provenance: bool = False,
    ) -> tuple[str, str]:
        pid = uuid4()
        sku = f"T241-{pid.hex[:8]}"
        total = (Decimal(price) * quantity).quantize(Decimal("0.01"))
        db.execute(
            """
            INSERT INTO public.products (id, sku, name, description, price, stock, category, currency)
            VALUES (%s, %s, %s, 'T-24.1 test product', %s, %s, 'Electronics', 'INR')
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
        return str(oid), str(pid)

    try:
        yield _create
    finally:
        for oid in created_order_ids:
            db.execute("delete from public.audit_logs where metadata->>'order_id' = %s", (str(oid),))
            db.execute("delete from public.payments where order_id = %s", (oid,))
            db.execute("delete from public.orders where id = %s", (oid,))
        for pid in created_product_ids:
            db.execute("delete from public.products where id = %s", (pid,))


def test_successful_inr_and_historical_usd_payments_and_zero_extra_stock_deduction(
    client: TestClient, db, payment_accounts, payment_order_factory
):
    cust_id, cust_headers = payment_accounts["customer_a"]
    inr_oid, inr_pid = payment_order_factory(cust_id, price="350.00", currency="INR", quantity=2, stock=8)
    usd_oid, usd_pid = payment_order_factory(cust_id, price="24.50", currency="USD", quantity=2, stock=5)

    req_inr = str(uuid4())
    req_usd = str(uuid4())

    resp_inr = client.post(
        f"/orders/{inr_oid}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": req_inr},
    )
    assert resp_inr.status_code == 201, resp_inr.text
    assert resp_inr.headers.get("cache-control") == "no-store"
    body_inr = resp_inr.json()
    assert body_inr["replayed"] is False
    assert body_inr["payment"]["status"] == "succeeded"
    assert body_inr["payment"]["amount"] == "700.00"
    assert body_inr["payment"]["currency"] == "INR"
    assert body_inr["payment"]["client_request_id"] == req_inr
    assert body_inr["order"]["status"] == "confirmed"
    assert body_inr["order"]["currency"] == "INR"

    resp_usd = client.post(
        f"/orders/{usd_oid}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": req_usd},
    )
    assert resp_usd.status_code == 201, resp_usd.text
    body_usd = resp_usd.json()
    assert body_usd["payment"]["amount"] == "49.00"
    assert body_usd["payment"]["currency"] == "USD"
    assert body_usd["order"]["status"] == "confirmed"
    assert body_usd["order"]["currency"] == "USD"

    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(inr_pid),)).fetchone()[0] == 8
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(usd_pid),)).fetchone()[0] == 5

    # Audit log integrity: 1 order.payment_confirmed + 1 payment.succeeded per order
    confirmed_audits = db.execute(
        "SELECT count(*) FROM public.audit_logs WHERE action = 'order.payment_confirmed' AND metadata->>'order_id' = %s",
        (inr_oid,),
    ).fetchone()[0]
    payment_audits = db.execute(
        "SELECT count(*) FROM public.audit_logs WHERE action = 'payment.succeeded' AND metadata->>'order_id' = %s",
        (inr_oid,),
    ).fetchone()[0]
    assert confirmed_audits == 1
    assert payment_audits == 1


def test_failed_payment_retry_idempotent_replays_and_conflicts(
    client: TestClient, db, payment_accounts, payment_order_factory
):
    cust_id, cust_headers = payment_accounts["customer_a"]
    oid_1, pid_1 = payment_order_factory(cust_id, price="199.00", currency="INR", quantity=1, stock=6)
    oid_2, _ = payment_order_factory(cust_id, price="99.00", currency="INR", quantity=1, stock=6)

    req_fail = str(uuid4())
    req_win = str(uuid4())

    # 1. Simulated failure retains pending status and does not change stock
    r_fail = client.post(
        f"/orders/{oid_1}/payments",
        headers=cust_headers,
        json={
            "outcome": "failed",
            "client_request_id": req_fail,
            "failure_reason": "card_declined",
        },
    )
    assert r_fail.status_code == 201, r_fail.text
    assert r_fail.json()["payment"]["status"] == "failed"
    assert r_fail.json()["payment"]["failure_reason"] == "card_declined"
    assert r_fail.json()["order"]["status"] == "pending"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_1),)).fetchone()[0] == 6

    # 2. Failed-payment idempotent replay returns 200 and creates no new payment
    r_fail_replay = client.post(
        f"/orders/{oid_1}/payments",
        headers=cust_headers,
        json={
            "outcome": "failed",
            "client_request_id": req_fail,
            "failure_reason": "card_declined",
        },
    )
    assert r_fail_replay.status_code == 200, r_fail_replay.text
    assert r_fail_replay.json()["replayed"] is True
    assert r_fail_replay.json()["payment"]["id"] == r_fail.json()["payment"]["id"]
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_1),)).fetchone()[0] == 1

    # 3. Same client_request_id with changed parameters or different order -> 409
    r_mismatch_outcome = client.post(
        f"/orders/{oid_1}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": req_fail},
    )
    assert r_mismatch_outcome.status_code == 409
    assert r_mismatch_outcome.headers.get("cache-control") == "no-store"

    r_mismatch_order = client.post(
        f"/orders/{oid_2}/payments",
        headers=cust_headers,
        json={
            "outcome": "failed",
            "client_request_id": req_fail,
            "failure_reason": "card_declined",
        },
    )
    assert r_mismatch_order.status_code == 409

    # 4. New client_request_id succeeds on retry
    r_win = client.post(
        f"/orders/{oid_1}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": req_win},
    )
    assert r_win.status_code == 201, r_win.text
    assert r_win.json()["order"]["status"] == "confirmed"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_1),)).fetchone()[0] == 6

    # 5. Replay after order confirmation AND even after original expires_at passes
    db.execute(
        "UPDATE public.orders SET expires_at = %s WHERE id = %s",
        (datetime.now(timezone.utc) - timedelta(minutes=5), UUID(oid_1)),
    )
    r_win_replay = client.post(
        f"/orders/{oid_1}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": req_win},
    )
    assert r_win_replay.status_code == 200, r_win_replay.text
    assert r_win_replay.json()["replayed"] is True
    assert r_win_replay.json()["payment"]["id"] == r_win.json()["payment"]["id"]

    # 6. Failed-payment replay after order confirmation also replays without inserting
    r_fail_replay_after = client.post(
        f"/orders/{oid_1}/payments",
        headers=cust_headers,
        json={
            "outcome": "failed",
            "client_request_id": req_fail,
            "failure_reason": "card_declined",
        },
    )
    assert r_fail_replay_after.status_code == 200, r_fail_replay_after.text
    assert r_fail_replay_after.json()["replayed"] is True
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_1),)).fetchone()[0] == 2


def test_expiry_enforcement_boundary_missing_and_lock_contention(
    client: TestClient, db, payment_accounts, payment_order_factory
):
    cust_id, cust_headers = payment_accounts["customer_a"]
    oid_expired, _ = payment_order_factory(
        cust_id,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=5),
    )
    oid_missing, _ = payment_order_factory(cust_id, expires_at=None)
    oid_boundary, _ = payment_order_factory(
        cust_id,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=1),
    )
    oid_lock_race, _ = payment_order_factory(
        cust_id,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )

    r_exp = client.post(
        f"/orders/{oid_expired}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert r_exp.status_code == 409
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_expired),)).fetchone()[0] == 0

    r_miss = client.post(
        f"/orders/{oid_missing}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert r_miss.status_code == 409
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_missing),)).fetchone()[0] == 0

    # Exact boundary: expires_at == clock_timestamp() (or already <=)
    time.sleep(1.1)
    r_bound = client.post(
        f"/orders/{oid_boundary}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert r_bound.status_code == 409
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_boundary),)).fetchone()[0] == 0

    # Lock contention expiry: hold FOR UPDATE while order expires, then release
    # Waiter starts transaction BEFORE expiry, blocks on FOR UPDATE, wakes AFTER expiry.
    # Because simulate_payment checks clock_timestamp() after FOR UPDATE, it must reject!
    with psycopg.connect(_admin_db_url()) as locker:
        with locker.transaction():
            locker.execute(
                "UPDATE public.orders SET expires_at = pg_catalog.clock_timestamp() + interval '0.5 seconds' WHERE id = %s",
                (UUID(oid_lock_race),),
            )
        lock_acquired = threading.Event()
        waiter_started = threading.Event()

        def _hold_lock():
            with psycopg.connect(_admin_db_url()) as c1:
                with c1.transaction():
                    c1.execute("SELECT id FROM public.orders WHERE id = %s FOR UPDATE", (UUID(oid_lock_race),)).fetchone()
                    lock_acquired.set()
                    waiter_started.wait(timeout=5)
                    time.sleep(0.8)  # let expires_at pass while waiter is blocked on FOR UPDATE

        def _waiter_pay():
            lock_acquired.wait(timeout=5)
            import asyncio

            async def _run():
                async with await psycopg.AsyncConnection.connect(_api_db_url()) as c2:
                    async with c2.transaction():
                        async with c2.cursor() as cur:
                            waiter_started.set()
                            return await payments_service.simulate_payment(
                                cur,
                                user_id=UUID(cust_id),
                                order_id=UUID(oid_lock_race),
                                outcome="succeeded",
                                client_request_id=uuid4(),
                            )

            return asyncio.run(_run())

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_hold_lock)
            f2 = pool.submit(_waiter_pay)
            f1.result()
            with pytest.raises(HTTPException) as exc_info:
                f2.result()
            assert exc_info.value.status_code == 409

    assert db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(oid_lock_race),)).fetchone()[0] == "pending"
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_lock_race),)).fetchone()[0] == 0


def test_authorization_ownership_and_payload_rejection(
    client: TestClient, db, payment_accounts, payment_order_factory
):
    cust_a_id, cust_a_headers = payment_accounts["customer_a"]
    _, cust_b_headers = payment_accounts["customer_b"]
    _, admin_headers = payment_accounts["admin"]
    oid_a, _ = payment_order_factory(cust_a_id)

    # Unauthenticated -> 401
    r_unauth = client.post(
        f"/orders/{oid_a}/payments",
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert r_unauth.status_code == 401
    assert r_unauth.headers.get("cache-control") == "no-store"

    # Admin -> 403
    r_admin = client.post(
        f"/orders/{oid_a}/payments",
        headers=admin_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert r_admin.status_code == 403
    assert r_admin.headers.get("cache-control") == "no-store"

    # Foreign customer -> 404
    r_foreign = client.post(
        f"/orders/{oid_a}/payments",
        headers=cust_b_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert r_foreign.status_code == 404
    assert r_foreign.headers.get("cache-control") == "no-store"

    # Nonexistent order -> 404
    r_missing = client.post(
        f"/orders/{uuid4()}/payments",
        headers=cust_a_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert r_missing.status_code == 404

    # Injected fields -> 422
    r_injected = client.post(
        f"/orders/{oid_a}/payments",
        headers=cust_a_headers,
        json={
            "outcome": "succeeded",
            "client_request_id": str(uuid4()),
            "amount": "0.01",
            "currency": "USD",
            "customer_id": cust_a_id,
        },
    )
    assert r_injected.status_code == 422
    assert r_injected.headers.get("cache-control") == "no-store"

    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_a),)).fetchone()[0] == 0


def test_concurrent_payments_and_concurrent_payment_vs_cancellation(
    db, payment_accounts, payment_order_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid_double, pid_double = payment_order_factory(cust_id, stock=10, quantity=2)
    oid_race_sf, _ = payment_order_factory(cust_id, stock=10, quantity=2)
    oid_cancel, pid_cancel = payment_order_factory(cust_id, stock=8, quantity=3, with_provenance=True)

    import asyncio

    def _run_pay(oid: str, outcome: str):
        async def _go():
            async with await psycopg.AsyncConnection.connect(_api_db_url()) as conn:
                try:
                    async with conn.transaction():
                        async with conn.cursor() as cur:
                            return await payments_service.simulate_payment(
                                cur,
                                user_id=UUID(cust_id),
                                order_id=UUID(oid),
                                outcome=outcome,
                                client_request_id=uuid4(),
                                failure_reason="declined" if outcome == "failed" else None,
                            )
                except HTTPException as exc:
                    return exc.status_code

        return asyncio.run(_go())

    def _run_cancel(oid: str):
        with psycopg.connect(_api_db_url()) as conn:
            try:
                with conn.transaction():
                    return conn.execute(
                        "SELECT status::text FROM public.cancel_order_with_restoration(%s, %s, %s)",
                        (UUID(cust_id), UUID(oid), "customer cancelled"),
                    ).fetchone()[0]
            except psycopg.errors.CheckViolation:
                return 409

    # 1. Concurrent successful payments -> exactly 1 succeeds, 1 gets 409
    with ThreadPoolExecutor(max_workers=2) as pool:
        res_a, res_b = list(pool.map(lambda _: _run_pay(oid_double, "succeeded"), range(2)))
    statuses = [r if isinstance(r, int) else 201 for r in (res_a, res_b)]
    assert sorted(statuses) == [201, 409]
    assert db.execute(
        "SELECT count(*) FROM public.payments WHERE order_id = %s AND status = 'succeeded'",
        (UUID(oid_double),),
    ).fetchone()[0] == 1
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_double),)).fetchone()[0] == 10

    # 2. Concurrent success and failure -> serialized cleanly
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_s = pool.submit(_run_pay, oid_race_sf, "succeeded")
        f_f = pool.submit(_run_pay, oid_race_sf, "failed")
        r_s, r_f = f_s.result(), f_f.result()
    assert not isinstance(r_s, int)  # succeeded always wins (either first or after failed)
    assert db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(oid_race_sf),)).fetchone()[0] == "confirmed"
    assert db.execute(
        "SELECT count(*) FROM public.payments WHERE order_id = %s AND status = 'succeeded'",
        (UUID(oid_race_sf),),
    ).fetchone()[0] == 1

    # 3. Concurrent payment and cancellation -> exactly one winner
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_pay = pool.submit(_run_pay, oid_cancel, "succeeded")
        f_can = pool.submit(_run_cancel, oid_cancel)
        r_pay, r_can = f_pay.result(), f_can.result()

    final_status = db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(oid_cancel),)).fetchone()[0]
    final_stock = db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_cancel),)).fetchone()[0]
    succeeded_count = db.execute(
        "SELECT count(*) FROM public.payments WHERE order_id = %s AND status = 'succeeded'",
        (UUID(oid_cancel),),
    ).fetchone()[0]
    if final_status == "confirmed":
        assert r_can == 409
        assert succeeded_count == 1
        assert final_stock == 8
    else:
        assert final_status == "cancelled"
        assert final_stock == 11
        if r_pay == 409:
            assert succeeded_count == 0
        else:
            # T-25.1 allows cancelling a newly confirmed order: payment settled (1) and cancellation restored stock once.
            assert r_can != 409
            assert succeeded_count == 1


def test_transaction_rollback_after_insert_and_after_confirmation(
    db, payment_accounts, payment_order_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid_1, _ = payment_order_factory(cust_id)
    oid_2, _ = payment_order_factory(cust_id)

    import asyncio

    # 1. Rollback after payment insertion (confirm_order_payment fails)
    async def _pay_once(oid: str):
        async with await psycopg.AsyncConnection.connect(_api_db_url()) as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    return await payments_service.simulate_payment(
                        cur,
                        user_id=UUID(cust_id),
                        order_id=UUID(oid),
                        outcome="succeeded",
                        client_request_id=uuid4(),
                    )

    with patch.object(payments_repository, "confirm_order_payment", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            asyncio.run(_pay_once(oid_1))

    assert db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(oid_1),)).fetchone()[0] == "pending"
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_1),)).fetchone()[0] == 0

    # 2. Rollback after order confirmation (audit_log insert fails)
    with patch.object(audit_repository, "insert_audit_log", side_effect=RuntimeError("audit boom")):
        with pytest.raises(RuntimeError, match="audit boom"):
            asyncio.run(_pay_once(oid_2))

    assert db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(oid_2),)).fetchone()[0] == "pending"
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_2),)).fetchone()[0] == 0
    assert db.execute(
        "SELECT count(*) FROM public.audit_logs WHERE metadata->>'order_id' = %s",
        (oid_2,),
    ).fetchone()[0] == 0


def test_lock_order_for_payment_least_privilege_and_search_path(db):
    assert db.execute(
        """
        SELECT prosecdef, proconfig, pg_get_userbyid(proowner)
        FROM pg_proc
        WHERE oid = 'public.lock_order_for_payment(uuid, uuid)'::regprocedure
        """
    ).fetchone() == (True, ['search_path=""'], "postgres")

    assert db.execute(
        """
        SELECT array_agg(rolname ORDER BY rolname)
        FROM pg_roles
        WHERE not rolsuper
          AND rolname <> 'postgres'
          AND has_function_privilege(oid, 'public.lock_order_for_payment(uuid, uuid)', 'EXECUTE')
        """
    ).fetchone() == (["shoppilot_api"],)

    assert not db.execute(
        "SELECT has_table_privilege('shoppilot_api', 'public.orders', 'UPDATE')"
    ).fetchone()[0]


def test_payment_history_endpoint_and_authorization(
    client: TestClient, db, payment_accounts, payment_order_factory
):
    cust_a_id, cust_a_headers = payment_accounts["customer_a"]
    _, cust_b_headers = payment_accounts["customer_b"]
    _, admin_headers = payment_accounts["admin"]
    oid_a, _ = payment_order_factory(cust_a_id, price="150.00", quantity=2, currency="INR")

    # Unauthenticated -> 401 with Cache-Control: no-store
    r_unauth = client.get(f"/orders/{oid_a}/payments")
    assert r_unauth.status_code == 401
    assert r_unauth.headers.get("cache-control") == "no-store"

    # Admin -> 403
    r_admin = client.get(f"/orders/{oid_a}/payments", headers=admin_headers)
    assert r_admin.status_code == 403
    assert r_admin.headers.get("cache-control") == "no-store"

    # Foreign customer -> 404
    r_foreign = client.get(f"/orders/{oid_a}/payments", headers=cust_b_headers)
    assert r_foreign.status_code == 404
    assert r_foreign.headers.get("cache-control") == "no-store"

    # Nonexistent order -> 404
    r_missing = client.get(f"/orders/{uuid4()}/payments", headers=cust_a_headers)
    assert r_missing.status_code == 404
    assert r_missing.headers.get("cache-control") == "no-store"

    # Submit failed then succeeded payment
    req_1 = str(uuid4())
    req_2 = str(uuid4())
    r_fail = client.post(
        f"/orders/{oid_a}/payments",
        headers=cust_a_headers,
        json={"outcome": "failed", "client_request_id": req_1, "failure_reason": "Card declined"},
    )
    assert r_fail.status_code == 201
    assert r_fail.json()["order"]["expires_at"] is not None

    r_ok = client.post(
        f"/orders/{oid_a}/payments",
        headers=cust_a_headers,
        json={"outcome": "succeeded", "client_request_id": req_2},
    )
    assert r_ok.status_code == 201

    r_hist = client.get(f"/orders/{oid_a}/payments", headers=cust_a_headers)
    assert r_hist.status_code == 200
    assert r_hist.headers.get("cache-control") == "no-store"
    items = r_hist.json()["items"]
    assert len(items) == 2
    assert items[0]["status"] == "succeeded"
    assert items[0]["client_request_id"] == req_2
    assert items[1]["status"] == "failed"
    assert items[1]["failure_reason"] == "Card declined"
    assert items[1]["client_request_id"] == req_1
    for item in items:
        assert item["amount"] == "300.00"
        assert item["currency"] == "INR"
        assert "request_fingerprint" not in item

    # Bounded result size (limit=1)
    r_bounded = client.get(f"/orders/{oid_a}/payments?limit=1", headers=cust_a_headers)
    assert r_bounded.status_code == 200
    assert len(r_bounded.json()["items"]) == 1
    assert r_bounded.json()["items"][0]["client_request_id"] == req_2

    # Order detail exposes expires_at
    r_order = client.get(f"/orders/{oid_a}?customer_view=true", headers=cust_a_headers)
    assert r_order.status_code == 200
    assert r_order.json()["expires_at"] is not None

