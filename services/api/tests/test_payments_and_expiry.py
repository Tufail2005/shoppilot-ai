"""PostgreSQL concurrency & transactional acceptance tests for Phase 24 (T-24.2).

Verifies transactional correctness, deterministic locking, idempotency,
and financial/inventory invariants across:
- simulated payment vs. order cancellation (both execution orders + simultaneous race)
- simulated payment vs. lazy & periodic order expiry (both execution orders + lock contention)
- duplicate operations, fingerprint conflicts, and cross-order idempotency races
- multi-order expiry sweeps with overlapping reversed products and concurrent activity
- batch/transaction rollback atomicity and legacy unverified provenance handling
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import threading
import time
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
from psycopg.errors import CheckViolation, DeadlockDetected
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.repositories import audit as audit_repository
from app.repositories import payments as payments_repository
from app.schemas.orders import OrderCreateItemIn
from app.services import orders as orders_service
from app.services import payments as payments_service
from tests.test_admin_overview import db  # noqa: F401
from tests.test_t24_1_payments_postgres import payment_accounts  # noqa: F401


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


def _wait_for_lock_waiter(
    admin_db: psycopg.Connection,
    *,
    query_fragment: str,
    timeout_seconds: float = 5.0,
) -> None:
    """Poll pg_stat_activity until a backend executing `query_fragment` is waiting on a lock."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        row = admin_db.execute(
            """
            SELECT count(*)
            FROM pg_stat_activity
            WHERE pid <> pg_backend_pid()
              AND datname = current_database()
              AND wait_event_type = 'Lock'
              AND query ILIKE %s
            """,
            (f"%{query_fragment}%",),
        ).fetchone()
        if row and row[0] > 0:
            return
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for lock waiter matching {query_fragment!r}")


@pytest.fixture()
def concurrency_factory(db):
    created_product_ids: list[UUID] = []
    created_order_ids: list[UUID] = []
    created_customer_ids: set[UUID] = set()

    def create_product(*, price: str = "250.00", stock: int = 10, currency: str = "INR") -> str:
        pid = uuid4()
        sku = f"T242-{pid.hex[:8]}"
        db.execute(
            """
            INSERT INTO public.products (id, sku, name, description, price, stock, category, currency)
            VALUES (%s, %s, %s, 'T-24.2 concurrency test product', %s, %s, 'Electronics', %s)
            """,
            (pid, sku, f"Product {sku}", Decimal(price), stock, currency),
        )
        created_product_ids.append(pid)
        return str(pid)

    def create_order(
        customer_id: str,
        *,
        items: list[tuple[str, int, str]] | None = None,
        status: str = "pending",
        price: str = "250.00",
        currency: str = "INR",
        quantity: int = 2,
        stock: int = 10,
        expires_at: datetime | None | str = "future",
        with_created_audit: bool = True,
        with_items: bool = True,
        stock_restored_at: datetime | None = None,
    ) -> tuple[str, list[str]]:
        created_customer_ids.add(UUID(customer_id))
        if items is None:
            if with_items:
                pid = create_product(price=price, stock=stock, currency=currency)
                item_specs = [(pid, quantity, price)]
            else:
                item_specs = []
        else:
            item_specs = items

        total = sum(
            (Decimal(unit_price) * qty for _, qty, unit_price in item_specs),
            Decimal("0.00"),
        ).quantize(Decimal("0.01"))

        if expires_at == "future":
            exp_val = datetime.now(timezone.utc) + timedelta(minutes=25)
        elif expires_at == "expired":
            exp_val = datetime.now(timezone.utc) - timedelta(minutes=5)
        else:
            exp_val = expires_at

        oid = uuid4()
        db.execute(
            """
            INSERT INTO public.orders (id, customer_id, status, total, currency, expires_at, stock_restored_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (oid, UUID(customer_id), status, total, currency, exp_val, stock_restored_at),
        )
        created_order_ids.append(oid)

        for pid_str, qty, unit_price in item_specs:
            db.execute(
                """
                INSERT INTO public.order_items (order_id, product_id, quantity, price)
                VALUES (%s, %s, %s, %s)
                """,
                (oid, UUID(pid_str), qty, Decimal(unit_price)),
            )

        if with_created_audit:
            db.execute(
                """
                INSERT INTO public.audit_logs (actor_id, actor_type, action, resource, metadata)
                VALUES (%s, 'customer', 'order.created', 'public.orders', jsonb_build_object('order_id', %s::text))
                """,
                (UUID(customer_id), str(oid)),
            )

        return str(oid), [pid_str for pid_str, _, _ in item_specs]

    def track_customer(customer_id: str) -> None:
        created_customer_ids.add(UUID(customer_id))

    try:
        yield {
            "create_product": create_product,
            "create_order": create_order,
            "track_customer": track_customer,
        }
    finally:
        for oid in created_order_ids:
            db.execute("delete from public.audit_logs where metadata->>'order_id' = %s", (str(oid),))
            db.execute("delete from public.payments where order_id = %s", (oid,))
            db.execute("delete from public.orders where id = %s", (oid,))
        for cid in created_customer_ids:
            db.execute(
                """
                delete from public.audit_logs
                where actor_id = %s
                   or metadata->>'order_id' in (select id::text from public.orders where customer_id = %s)
                """,
                (cid, cid),
            )
            db.execute("delete from public.payments where customer_id = %s", (cid,))
            db.execute("delete from public.orders where customer_id = %s", (cid,))
        for pid in created_product_ids:
            db.execute("delete from public.products where id = %s", (pid,))


def _run_simulate_payment(
    *,
    customer_id: str,
    order_id: str,
    outcome: str = "succeeded",
    client_request_id: UUID | None = None,
    failure_reason: str | None = None,
    commit_on_expired: bool = True,
):
    req_id = client_request_id or uuid4()

    async def _go():
        async with await psycopg.AsyncConnection.connect(_api_db_url()) as conn:
            expired_exc: payments_service.OrderExpiredConflict | None = None
            try:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        try:
                            return await payments_service.simulate_payment(
                                cur,
                                user_id=UUID(customer_id),
                                order_id=UUID(order_id),
                                outcome=outcome,
                                client_request_id=req_id,
                                failure_reason=failure_reason,
                            )
                        except payments_service.OrderExpiredConflict as exc:
                            if not commit_on_expired:
                                raise
                            expired_exc = exc
                if expired_exc is not None:
                    return 409, expired_exc.detail
            except HTTPException as exc:
                return exc.status_code, exc.detail

    return asyncio.run(_go())


def _run_cancel(customer_id: str, order_id: str, reason: str = "customer cancelled"):
    with psycopg.connect(_api_db_url()) as conn:
        try:
            with conn.transaction():
                row = conn.execute(
                    "SELECT status::text, stock_restored_at FROM public.cancel_order_with_restoration(%s, %s, %s)",
                    (UUID(customer_id), UUID(order_id), reason),
                ).fetchone()
                return 200, row[0], row[1]
        except CheckViolation as exc:
            return 409, str(exc), None


def _order_snapshot(db: psycopg.Connection, order_id: str) -> dict:
    row = db.execute(
        """
        SELECT status::text, total, currency, stock_restored_at
        FROM public.orders
        WHERE id = %s
        """,
        (UUID(order_id),),
    ).fetchone()
    payments = db.execute(
        """
        SELECT id, status, amount, currency
        FROM public.payments
        WHERE order_id = %s
        ORDER BY created_at ASC, id ASC
        """,
        (UUID(order_id),),
    ).fetchall()
    audits = db.execute(
        """
        SELECT action, actor_type::text, metadata
        FROM public.audit_logs
        WHERE metadata->>'order_id' = %s
        ORDER BY created_at ASC, id ASC
        """,
        (order_id,),
    ).fetchall()
    refund_count = db.execute(
        "SELECT count(*) FROM shoppilot_ticket.refund_decisions WHERE order_id = %s",
        (UUID(order_id),),
    ).fetchone()[0]
    return {
        "status": row[0],
        "total": row[1],
        "currency": row[2],
        "stock_restored_at": row[3],
        "payments": payments,
        "audits": audits,
        "refund_count": refund_count,
    }


# ---------------------------------------------------------------------------
# 2. Payment versus cancellation
# ---------------------------------------------------------------------------


def test_payment_vs_cancellation_cancel_acquires_lock_first(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid, [pid] = concurrency_factory["create_order"](
        cust_id, status="pending", price="300.00", quantity=3, stock=10
    )

    cancel_locked = threading.Event()
    release_cancel = threading.Event()
    cancel_result: list[tuple] = []

    def _cancel_worker():
        with psycopg.connect(_api_db_url()) as conn:
            with conn.transaction():
                row = conn.execute(
                    "SELECT status::text FROM public.cancel_order_with_restoration(%s, %s, %s)",
                    (UUID(cust_id), UUID(oid), "changed mind"),
                ).fetchone()
                cancel_locked.set()
                assert release_cancel.wait(timeout=5.0)
                cancel_result.append(row)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_cancel = pool.submit(_cancel_worker)
        assert cancel_locked.wait(timeout=5.0)
        f_pay = pool.submit(
            _run_simulate_payment,
            customer_id=cust_id,
            order_id=oid,
            outcome="succeeded",
        )
        _wait_for_lock_waiter(db, query_fragment="lock_order_for_payment")
        release_cancel.set()
        f_cancel.result()
        pay_res = f_pay.result()

    assert cancel_result == [("cancelled",)]
    assert isinstance(pay_res, tuple) and pay_res[0] == 409

    snap = _order_snapshot(db, oid)
    assert snap["status"] == "cancelled"
    assert snap["stock_restored_at"] is not None
    assert snap["payments"] == []
    assert snap["refund_count"] == 0
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 13

    actions = [a[0] for a in snap["audits"]]
    assert actions == ["order.created", "order.cancelled"]
    cancel_meta = snap["audits"][1][2]
    assert cancel_meta["stock_restored"] is True
    assert cancel_meta["requires_refund"] is False


def test_payment_vs_cancellation_payment_acquires_lock_first(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid, [pid] = concurrency_factory["create_order"](
        cust_id, status="pending", price="300.00", quantity=3, stock=10
    )

    pay_locked = threading.Event()
    release_pay = threading.Event()
    orig_lock = payments_repository.lock_order_for_payment

    async def _wrapped_lock(cursor, *, actor_id, order_id):
        res = await orig_lock(cursor, actor_id=actor_id, order_id=order_id)
        pay_locked.set()
        assert release_pay.wait(timeout=5.0)
        return res

    with patch.object(payments_repository, "lock_order_for_payment", side_effect=_wrapped_lock):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_pay = pool.submit(
                _run_simulate_payment,
                customer_id=cust_id,
                order_id=oid,
                outcome="succeeded",
            )
            assert pay_locked.wait(timeout=5.0)
            f_cancel = pool.submit(_run_cancel, cust_id, oid, "cancel after pay")
            _wait_for_lock_waiter(db, query_fragment="cancel_order_with_restoration")
            release_pay.set()
            pay_res, replayed = f_pay.result()
            cancel_res = f_cancel.result()

    assert replayed is False
    assert pay_res["payment"]["status"] == "succeeded"
    assert cancel_res[0] == 200 and cancel_res[1] == "cancelled"

    snap = _order_snapshot(db, oid)
    assert snap["status"] == "cancelled"
    assert snap["stock_restored_at"] is not None
    assert len(snap["payments"]) == 1
    assert snap["payments"][0][1:] == ("succeeded", Decimal("900.00"), "INR")
    assert snap["refund_count"] == 0  # No refund or settlement fabricated
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 13

    actions = [a[0] for a in snap["audits"]]
    assert len(actions) == 4
    assert actions[0] == "order.created"
    assert actions[-1] == "order.cancelled"
    assert set(actions[1:3]) == {"order.payment_confirmed", "payment.succeeded"}
    cancel_meta = snap["audits"][-1][2]
    assert cancel_meta["previous_status"] == "confirmed"
    assert cancel_meta["new_status"] == "cancelled"
    assert cancel_meta["stock_restored"] is True
    assert cancel_meta["requires_refund"] is True


def test_payment_vs_cancellation_simultaneous_race(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid, [pid] = concurrency_factory["create_order"](
        cust_id, status="pending", price="200.00", quantity=2, stock=10
    )
    barrier = threading.Barrier(2)

    def _pay():
        barrier.wait(timeout=5.0)
        return _run_simulate_payment(customer_id=cust_id, order_id=oid, outcome="succeeded")

    def _cancel():
        barrier.wait(timeout=5.0)
        return _run_cancel(cust_id, oid, "simultaneous cancel")

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_pay = pool.submit(_pay)
        f_cancel = pool.submit(_cancel)
        pay_res = f_pay.result()
        cancel_res = f_cancel.result()

    assert cancel_res[0] == 200 and cancel_res[1] == "cancelled"
    snap = _order_snapshot(db, oid)
    assert snap["status"] == "cancelled"
    assert snap["stock_restored_at"] is not None
    assert snap["refund_count"] == 0
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 12

    cancel_meta = [a[2] for a in snap["audits"] if a[0] == "order.cancelled"]
    assert len(cancel_meta) == 1
    if isinstance(pay_res, tuple) and pay_res[0] == 409:
        assert snap["payments"] == []
        assert cancel_meta[0]["requires_refund"] is False
    else:
        assert len(snap["payments"]) == 1
        assert snap["payments"][0][1:] == ("succeeded", Decimal("400.00"), "INR")
        assert cancel_meta[0]["requires_refund"] is True


# ---------------------------------------------------------------------------
# 3. Payment versus expiry
# ---------------------------------------------------------------------------


def test_payment_vs_expiry_confirmed_order_never_expires(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid, [pid] = concurrency_factory["create_order"](
        cust_id, status="pending", price="150.00", quantity=2, stock=10, expires_at="future"
    )

    pay_res, replayed = _run_simulate_payment(customer_id=cust_id, order_id=oid, outcome="succeeded")
    assert replayed is False
    assert pay_res["order"]["status"] == "confirmed"

    # Even if expires_at were in the past, confirmed orders cannot expire or restore stock.
    with psycopg.connect(_api_db_url()) as conn:
        with conn.transaction():
            expired_count = conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]
            lazy_res = conn.execute(
                "SELECT public.expire_pending_order_for_payment(%s, %s)",
                (UUID(cust_id), UUID(oid)),
            ).fetchone()[0]
    assert expired_count == 0
    assert lazy_res is False

    snap = _order_snapshot(db, oid)
    assert snap["status"] == "confirmed"
    assert snap["stock_restored_at"] is None
    assert len(snap["payments"]) == 1
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 10


def test_payment_vs_expiry_lock_contention_cannot_bypass_deadline(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid, [pid] = concurrency_factory["create_order"](
        cust_id,
        status="pending",
        price="250.00",
        quantity=2,
        stock=10,
        expires_at=datetime.now(timezone.utc) + timedelta(milliseconds=350),
    )

    locked = threading.Event()
    release = threading.Event()

    def _lock_holder():
        with psycopg.connect(_admin_db_url()) as conn:
            with conn.transaction():
                conn.execute("SELECT id FROM public.orders WHERE id = %s FOR UPDATE", (UUID(oid),)).fetchone()
                locked.set()
                assert release.wait(timeout=5.0)
                raise psycopg.Rollback()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_holder = pool.submit(_lock_holder)
        assert locked.wait(timeout=5.0)
        f_pay = pool.submit(
            _run_simulate_payment,
            customer_id=cust_id,
            order_id=oid,
            outcome="succeeded",
        )
        _wait_for_lock_waiter(db, query_fragment="lock_order_for_payment")
        # Wait until DB clock passes expires_at while payment is waiting on the lock.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            passed = db.execute(
                "SELECT expires_at <= pg_catalog.clock_timestamp() FROM public.orders WHERE id = %s",
                (UUID(oid),),
            ).fetchone()[0]
            if passed:
                break
            time.sleep(0.05)
        assert passed
        release.set()
        f_holder.result()
        pay_res = f_pay.result()

    assert pay_res == (409, "Order has expired.")
    snap = _order_snapshot(db, oid)
    assert snap["status"] == "cancelled"
    assert snap["stock_restored_at"] is not None
    assert snap["payments"] == []
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 12
    actions = [a[0] for a in snap["audits"]]
    assert actions == ["order.created", "order.expired_reconciled"]
    assert snap["audits"][1][2]["reason"] == "lazy_payment_expiry"


def test_payment_vs_expiry_lazy_http_commits_before_409(
    client: TestClient, db, payment_accounts, concurrency_factory
):
    cust_id, cust_headers = payment_accounts["customer_a"]
    oid, [pid] = concurrency_factory["create_order"](
        cust_id, status="pending", price="400.00", quantity=2, stock=10, expires_at="expired"
    )

    resp = client.post(
        f"/orders/{oid}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert resp.status_code == 409
    assert resp.headers.get("cache-control") == "no-store"

    snap = _order_snapshot(db, oid)
    assert snap["status"] == "cancelled"
    assert snap["stock_restored_at"] is not None
    assert snap["payments"] == []
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 12
    assert [a[0] for a in snap["audits"]] == ["order.created", "order.expired_reconciled"]

    # Retry after reconciliation returns 409 and does not double-restore stock.
    resp_2 = client.post(
        f"/orders/{oid}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert resp_2.status_code == 409
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 12


def test_payment_vs_expiry_periodic_sweep_skips_locked_and_orders_races(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid_locked, [pid_locked] = concurrency_factory["create_order"](
        cust_id, status="pending", price="100.00", quantity=2, stock=10, expires_at="expired"
    )
    oid_free, [pid_free] = concurrency_factory["create_order"](
        cust_id, status="pending", price="100.00", quantity=3, stock=10, expires_at="expired"
    )
    oid_unexpired, [pid_unexp] = concurrency_factory["create_order"](
        cust_id, status="pending", price="100.00", quantity=2, stock=10, expires_at="future"
    )

    locked = threading.Event()
    release = threading.Event()

    def _hold_lock():
        with psycopg.connect(_admin_db_url()) as conn:
            with conn.transaction():
                conn.execute("SELECT id FROM public.orders WHERE id = %s FOR UPDATE", (UUID(oid_locked),)).fetchone()
                locked.set()
                assert release.wait(timeout=5.0)
                raise psycopg.Rollback()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_hold = pool.submit(_hold_lock)
        assert locked.wait(timeout=5.0)
        with psycopg.connect(_api_db_url()) as conn:
            with conn.transaction():
                swept = conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]
        assert swept == 1
        release.set()
        f_hold.result()

    assert db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(oid_free),)).fetchone()[0] == "cancelled"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_free),)).fetchone()[0] == 13
    assert db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(oid_locked),)).fetchone()[0] == "pending"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_locked),)).fetchone()[0] == 10

    # Ordered race 1: sweep locks oid_locked first -> payment unblocks with 409
    with ThreadPoolExecutor(max_workers=1) as pool:
        with psycopg.connect(_api_db_url()) as sweep_conn:
            with sweep_conn.transaction():
                swept_2 = sweep_conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]
                assert swept_2 == 1
                f_pay = pool.submit(_run_simulate_payment, customer_id=cust_id, order_id=oid_locked, outcome="succeeded")
                _wait_for_lock_waiter(db, query_fragment="lock_order_for_payment")
                # commit happens on context exit before pool.shutdown(wait=True)
        pay_after_sweep = f_pay.result()
    assert pay_after_sweep[0] == 409
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_locked),)).fetchone()[0] == 12

    # Ordered race 2: unexpired payment locks first -> sweep skips & post-commit never expires
    pay_locked = threading.Event()
    release_pay = threading.Event()
    orig_lock = payments_repository.lock_order_for_payment

    async def _wrapped_lock(cursor, *, actor_id, order_id):
        res = await orig_lock(cursor, actor_id=actor_id, order_id=order_id)
        pay_locked.set()
        assert release_pay.wait(timeout=5.0)
        return res

    with patch.object(payments_repository, "lock_order_for_payment", side_effect=_wrapped_lock):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_pay = pool.submit(_run_simulate_payment, customer_id=cust_id, order_id=oid_unexpired, outcome="succeeded")
            assert pay_locked.wait(timeout=5.0)
            with psycopg.connect(_api_db_url()) as conn:
                with conn.transaction():
                    assert conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0] == 0
            release_pay.set()
            pay_ok, _ = f_pay.result()
    assert pay_ok["order"]["status"] == "confirmed"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_unexp),)).fetchone()[0] == 10


def test_payment_vs_expiry_simultaneous_race_on_expired_order(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid, [pid] = concurrency_factory["create_order"](
        cust_id, status="pending", price="180.00", quantity=2, stock=10, expires_at="expired"
    )
    barrier = threading.Barrier(2)

    def _pay():
        barrier.wait(timeout=5.0)
        return _run_simulate_payment(customer_id=cust_id, order_id=oid, outcome="succeeded")

    def _sweep():
        barrier.wait(timeout=5.0)
        with psycopg.connect(_api_db_url()) as conn:
            with conn.transaction():
                return conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_pay = pool.submit(_pay)
        f_sweep = pool.submit(_sweep)
        pay_res = f_pay.result()
        _ = f_sweep.result()

    assert pay_res[0] == 409
    snap = _order_snapshot(db, oid)
    assert snap["status"] == "cancelled"
    assert snap["stock_restored_at"] is not None
    assert snap["payments"] == []
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 12
    assert len([a for a in snap["audits"] if a[0] == "order.expired_reconciled"]) == 1


# ---------------------------------------------------------------------------
# 4. Duplicate operations and idempotency
# ---------------------------------------------------------------------------


def test_duplicate_operations_and_cross_order_idempotency_races(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]

    # 4a. Two simultaneous succeeded payments for one order (different request IDs)
    oid_dup_pay, _ = concurrency_factory["create_order"](cust_id, stock=10, quantity=2)
    b1 = threading.Barrier(2)

    def _pay_dup():
        b1.wait(timeout=5.0)
        return _run_simulate_payment(customer_id=cust_id, order_id=oid_dup_pay, outcome="succeeded")

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1, r2 = list(pool.map(lambda _: _pay_dup(), range(2)))
    codes = sorted(r[0] if isinstance(r, tuple) and isinstance(r[0], int) else 201 for r in (r1, r2))
    assert codes == [201, 409]
    snap_dup = _order_snapshot(db, oid_dup_pay)
    assert snap_dup["status"] == "confirmed"
    assert len(snap_dup["payments"]) == 1
    assert len([a for a in snap_dup["audits"] if a[0] == "payment.succeeded"]) == 1

    # 4b. Simultaneous succeeded and failed payment attempts
    oid_sf, _ = concurrency_factory["create_order"](cust_id, stock=10, quantity=2)
    b2 = threading.Barrier(2)

    def _pay_sf(outcome: str):
        b2.wait(timeout=5.0)
        return _run_simulate_payment(
            customer_id=cust_id,
            order_id=oid_sf,
            outcome=outcome,
            failure_reason="insufficient funds" if outcome == "failed" else None,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fs = pool.submit(_pay_sf, "succeeded")
        ff = pool.submit(_pay_sf, "failed")
        rs, rf = fs.result(), ff.result()
    assert not (isinstance(rs, tuple) and isinstance(rs[0], int))  # succeeded always wins
    snap_sf = _order_snapshot(db, oid_sf)
    assert snap_sf["status"] == "confirmed"
    assert len([p for p in snap_sf["payments"] if p[1] == "succeeded"]) == 1

    # 4c. Duplicate cancellation attempts
    oid_dup_can, [pid_dup_can] = concurrency_factory["create_order"](cust_id, stock=10, quantity=4)
    b3 = threading.Barrier(2)

    def _can_dup():
        b3.wait(timeout=5.0)
        return _run_cancel(cust_id, oid_dup_can, "duplicate cancel")

    with ThreadPoolExecutor(max_workers=2) as pool:
        c1, c2 = list(pool.map(lambda _: _can_dup(), range(2)))
    assert sorted([c1[0], c2[0]]) == [200, 409]
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_dup_can),)).fetchone()[0] == 14
    assert len([a for a in _order_snapshot(db, oid_dup_can)["audits"] if a[0] == "order.cancelled"]) == 1

    # 4d. Concurrent expiry sweeps
    oid_e1, [pid_e1] = concurrency_factory["create_order"](cust_id, stock=10, quantity=1, expires_at="expired")
    oid_e2, [pid_e2] = concurrency_factory["create_order"](cust_id, stock=10, quantity=2, expires_at="expired")
    b4 = threading.Barrier(2)

    def _sweep_once():
        b4.wait(timeout=5.0)
        with psycopg.connect(_api_db_url()) as conn:
            with conn.transaction():
                return conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        s1, s2 = list(pool.map(lambda _: _sweep_once(), range(2)))
    assert s1 + s2 == 2
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_e1),)).fetchone()[0] == 11
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_e2),)).fetchone()[0] == 12

    # 4e. Identical request ID & fingerprint + mismatched parameters
    oid_idem, _ = concurrency_factory["create_order"](cust_id, stock=10, quantity=2)
    shared_req_id = uuid4()
    res_first, replayed_first = _run_simulate_payment(
        customer_id=cust_id,
        order_id=oid_idem,
        outcome="failed",
        client_request_id=shared_req_id,
        failure_reason="card declined",
    )
    assert replayed_first is False
    res_replay, replayed_second = _run_simulate_payment(
        customer_id=cust_id,
        order_id=oid_idem,
        outcome="failed",
        client_request_id=shared_req_id,
        failure_reason="card declined",
    )
    assert replayed_second is True
    assert res_replay["payment"]["id"] == res_first["payment"]["id"]

    res_mismatch = _run_simulate_payment(
        customer_id=cust_id,
        order_id=oid_idem,
        outcome="succeeded",
        client_request_id=shared_req_id,
    )
    assert res_mismatch == (409, "This payment request ID was already used with different details.")

    # 4f. Same customer/request ID concurrently submitted against DIFFERENT orders
    # Use a barrier right after lock_order_for_payment so both hold their respective
    # order locks before either inserts into public.payments (exercises ON CONFLICT race).
    oid_cross_1, _ = concurrency_factory["create_order"](cust_id, stock=10, quantity=1)
    oid_cross_2, _ = concurrency_factory["create_order"](cust_id, stock=10, quantity=1)
    cross_req_id = uuid4()
    orig_lock = payments_repository.lock_order_for_payment
    lock_barrier = threading.Barrier(2)

    async def _barrier_lock(cursor, *, actor_id, order_id):
        res = await orig_lock(cursor, actor_id=actor_id, order_id=order_id)
        lock_barrier.wait(timeout=5.0)
        return res

    with patch.object(payments_repository, "lock_order_for_payment", side_effect=_barrier_lock):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_c1 = pool.submit(
                _run_simulate_payment,
                customer_id=cust_id,
                order_id=oid_cross_1,
                outcome="succeeded",
                client_request_id=cross_req_id,
            )
            f_c2 = pool.submit(
                _run_simulate_payment,
                customer_id=cust_id,
                order_id=oid_cross_2,
                outcome="succeeded",
                client_request_id=cross_req_id,
            )
            rc1, rc2 = f_c1.result(), f_c2.result()

    outcomes = sorted(r[0] if isinstance(r, tuple) and isinstance(r[0], int) else 201 for r in (rc1, rc2))
    assert outcomes == [201, 409]
    s1_cross = _order_snapshot(db, oid_cross_1)
    s2_cross = _order_snapshot(db, oid_cross_2)
    assert sorted([s1_cross["status"], s2_cross["status"]]) == ["confirmed", "pending"]
    assert len(s1_cross["payments"]) + len(s2_cross["payments"]) == 1


# ---------------------------------------------------------------------------
# 5. Multi-order concurrency and deadlock verification
# ---------------------------------------------------------------------------


def test_multi_order_overlapping_reversed_products_no_deadlock(
    db, payment_accounts, concurrency_factory
):
    cust_a, _ = payment_accounts["customer_a"]
    cust_b, _ = payment_accounts["customer_b"]
    concurrency_factory["track_customer"](cust_a)
    concurrency_factory["track_customer"](cust_b)

    p1 = concurrency_factory["create_product"](price="100.00", stock=50)
    p2 = concurrency_factory["create_product"](price="200.00", stock=50)
    p3 = concurrency_factory["create_product"](price="300.00", stock=50)
    pids_sorted = sorted([p1, p2, p3])
    p_low, p_mid, p_high = pids_sorted

    # Expired orders with reversed product combinations
    o1, _ = concurrency_factory["create_order"](
        cust_a, items=[(p_low, 2, "100.00"), (p_high, 3, "300.00")], expires_at="expired"
    )
    o2, _ = concurrency_factory["create_order"](
        cust_b, items=[(p_high, 4, "300.00"), (p_low, 1, "100.00")], expires_at="expired"
    )
    o3, _ = concurrency_factory["create_order"](
        cust_a, items=[(p_mid, 5, "200.00"), (p_low, 2, "100.00"), (p_high, 1, "300.00")], expires_at="expired"
    )
    o4, _ = concurrency_factory["create_order"](
        cust_b, items=[(p_high, 2, "300.00"), (p_mid, 3, "200.00")], expires_at="expired"
    )
    # Active orders for concurrent cancel & payment
    o_cancel, _ = concurrency_factory["create_order"](
        cust_a, items=[(p_high, 2, "300.00"), (p_low, 1, "100.00")], expires_at="future"
    )
    o_pay, _ = concurrency_factory["create_order"](
        cust_b, items=[(p_low, 1, "100.00"), (p_mid, 1, "200.00")], expires_at="future"
    )

    barrier = threading.Barrier(5)

    def _sweep(limit: int):
        barrier.wait(timeout=5.0)
        total = 0
        with psycopg.connect(_api_db_url()) as conn:
            for _ in range(4):
                with conn.transaction():
                    n = conn.execute("SELECT public.expire_stale_pending_orders(%s)", (limit,)).fetchone()[0]
                    total += n
                    if n == 0:
                        break
        return total

    def _create_reversed_order():
        barrier.wait(timeout=5.0)
        async def _go():
            async with await psycopg.AsyncConnection.connect(_api_db_url()) as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        order, _ = await orders_service.create_order(
                            cur,
                            user_id=UUID(cust_a),
                            mode="buy_now",
                            items=[
                                OrderCreateItemIn(product_id=UUID(p_high), quantity=1),
                                OrderCreateItemIn(product_id=UUID(p_low), quantity=2),
                            ],
                            client_request_id=uuid4(),
                        )
                        return order
        return asyncio.run(_go())

    def _cancel_active():
        barrier.wait(timeout=5.0)
        return _run_cancel(cust_a, o_cancel, "concurrent cancel")

    def _pay_active():
        barrier.wait(timeout=5.0)
        return _run_simulate_payment(customer_id=cust_b, order_id=o_pay, outcome="succeeded")

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_s1 = pool.submit(_sweep, 2)
        f_s2 = pool.submit(_sweep, 2)
        f_create = pool.submit(_create_reversed_order)
        f_cancel = pool.submit(_cancel_active)
        f_pay = pool.submit(_pay_active)

        swept_total = f_s1.result() + f_s2.result()
        created_order = f_create.result()
        cancel_res = f_cancel.result()
        pay_res, _ = f_pay.result()

    assert swept_total == 4
    assert created_order["status"] == "pending"
    assert cancel_res[0] == 200 and cancel_res[1] == "cancelled"
    assert pay_res["order"]["status"] == "confirmed"

    # Expected stock:
    # p_low: 50 + (2 + 1 + 2 [expired]) + 1 [o_cancel] - 2 [created] = 54
    # p_mid: 50 + (5 + 3 [expired]) = 58
    # p_high: 50 + (3 + 4 + 1 + 2 [expired]) + 2 [o_cancel] - 1 [created] = 61
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(p_low),)).fetchone()[0] == 54
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(p_mid),)).fetchone()[0] == 58
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(p_high),)).fetchone()[0] == 61

    for oid in (o1, o2, o3, o4):
        snap = _order_snapshot(db, oid)
        assert snap["status"] == "cancelled"
        assert snap["stock_restored_at"] is not None
        assert len([a for a in snap["audits"] if a[0] == "order.expired_reconciled"]) == 1


# ---------------------------------------------------------------------------
# 6. Rollback atomicity & legacy provenance invariants
# ---------------------------------------------------------------------------


def test_batch_and_transaction_rollbacks_leave_no_partial_effects(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    p1 = concurrency_factory["create_product"](price="100.00", stock=10)
    o_b1, _ = concurrency_factory["create_order"](cust_id, items=[(p1, 2, "100.00")], expires_at="expired")
    o_b2, _ = concurrency_factory["create_order"](cust_id, items=[(p1, 3, "100.00")], expires_at="expired")

    # Batch expiry rollback -> neither order nor product stock changes
    with psycopg.connect(_api_db_url()) as conn:
        with pytest.raises(RuntimeError, match="batch abort"):
            with conn.transaction():
                swept = conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]
                assert swept == 2
                raise RuntimeError("batch abort")

    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(p1),)).fetchone()[0] == 10
    for oid in (o_b1, o_b2):
        snap = _order_snapshot(db, oid)
        assert snap["status"] == "pending"
        assert snap["stock_restored_at"] is None
        assert [a[0] for a in snap["audits"]] == ["order.created"]

    # Rollback after cancel_order_with_restoration -> stock & status unchanged
    with psycopg.connect(_api_db_url()) as conn:
        with pytest.raises(RuntimeError, match="cancel abort"):
            with conn.transaction():
                conn.execute(
                    "SELECT public.cancel_order_with_restoration(%s, %s, %s)",
                    (UUID(cust_id), UUID(o_b1), "abort test"),
                )
                raise RuntimeError("cancel abort")

    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(p1),)).fetchone()[0] == 10
    assert _order_snapshot(db, o_b1)["status"] == "pending"

    # Rollback after payment insert (confirm fails) & after confirmation (audit fails)
    o_pay1, _ = concurrency_factory["create_order"](cust_id, items=[(p1, 1, "100.00")], expires_at="future")
    o_pay2, _ = concurrency_factory["create_order"](cust_id, items=[(p1, 1, "100.00")], expires_at="future")

    with patch.object(payments_repository, "confirm_order_payment", side_effect=RuntimeError("confirm boom")):
        with pytest.raises(RuntimeError, match="confirm boom"):
            _run_simulate_payment(customer_id=cust_id, order_id=o_pay1, outcome="succeeded")
    assert _order_snapshot(db, o_pay1)["status"] == "pending"
    assert _order_snapshot(db, o_pay1)["payments"] == []

    with patch.object(audit_repository, "insert_audit_log", side_effect=RuntimeError("audit boom")):
        with pytest.raises(RuntimeError, match="audit boom"):
            _run_simulate_payment(customer_id=cust_id, order_id=o_pay2, outcome="succeeded")
    assert _order_snapshot(db, o_pay2)["status"] == "pending"
    assert _order_snapshot(db, o_pay2)["payments"] == []
    assert _order_snapshot(db, o_pay2)["audits"][0][0] == "order.created"
    assert len(_order_snapshot(db, o_pay2)["audits"]) == 1


def test_legacy_order_without_provenance_skips_stock_restoration(
    db, payment_accounts, concurrency_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    oid, [pid] = concurrency_factory["create_order"](
        cust_id,
        status="pending",
        price="120.00",
        quantity=4,
        stock=10,
        expires_at="expired",
        with_created_audit=False,
    )

    with psycopg.connect(_api_db_url()) as conn:
        with conn.transaction():
            swept = conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]
    assert swept == 1

    snap = _order_snapshot(db, oid)
    assert snap["status"] == "cancelled"
    assert snap["stock_restored_at"] is None
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid),)).fetchone()[0] == 10
    assert len(snap["audits"]) == 1
    meta = snap["audits"][0][2]
    assert meta["stock_restored"] is False
    assert meta["stock_restoration_skipped_reason"] == "unverified_reservation_provenance"
