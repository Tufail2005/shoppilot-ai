"""PostgreSQL integration and concurrency tests for Phase 24 (T-24.3) order expiry."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import threading
import time
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.errors import InsufficientPrivilege, InvalidParameterValue

from app.main import app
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


@pytest.fixture()
def expiry_order_factory(db):
    created_product_ids: list[UUID] = []
    created_order_ids: list[UUID] = []

    def _create(
        customer_id: str,
        *,
        status: str = "pending",
        price: str = "250.00",
        currency: str = "INR",
        quantity: int = 2,
        stock: int = 10,
        expires_at: datetime | None | object = "expired",
        with_created_audit: bool = True,
        with_items: bool = True,
        stock_restored_at: datetime | None = None,
    ) -> tuple[str, str]:
        pid = uuid4()
        sku = f"T243-{pid.hex[:8]}"
        total = (Decimal(price) * quantity).quantize(Decimal("0.01")) if with_items else Decimal("0.00")
        db.execute(
            """
            INSERT INTO public.products (id, sku, name, description, price, stock, category, currency)
            VALUES (%s, %s, %s, 'T-24.3 test product', %s, %s, 'Electronics', 'INR')
            """,
            (pid, sku, f"Product {sku}", Decimal(price), stock),
        )
        created_product_ids.append(pid)

        oid = uuid4()
        if expires_at == "expired":
            exp_val = datetime.now(timezone.utc) - timedelta(minutes=5)
        elif expires_at == "future":
            exp_val = datetime.now(timezone.utc) + timedelta(minutes=25)
        else:
            exp_val = expires_at

        db.execute(
            """
            INSERT INTO public.orders (id, customer_id, status, total, currency, expires_at, stock_restored_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (oid, UUID(customer_id), status, total, currency, exp_val, stock_restored_at),
        )
        created_order_ids.append(oid)

        if with_items:
            db.execute(
                """
                INSERT INTO public.order_items (order_id, product_id, quantity, price)
                VALUES (%s, %s, %s, %s)
                """,
                (oid, pid, quantity, Decimal(price)),
            )

        if with_created_audit:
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


def test_expiry_function_privileges_and_bounds(db):
    for fn_sig in (
        "public.expire_stale_pending_orders(integer)",
        "public.expire_pending_order_for_payment(uuid,uuid)",
    ):
        row = db.execute(
            """
            SELECT prosecdef, proconfig, pg_get_userbyid(proowner)
            FROM pg_proc
            WHERE oid = %s::regprocedure
            """,
            (fn_sig,),
        ).fetchone()
        assert row == (True, ['search_path=""'], "postgres"), fn_sig

        roles = db.execute(
            """
            SELECT array_agg(rolname ORDER BY rolname)
            FROM pg_roles
            WHERE not rolsuper
              AND rolname <> 'postgres'
              AND has_function_privilege(oid, %s, 'EXECUTE')
            """,
            (fn_sig,),
        ).fetchone()[0]
        assert roles == ["shoppilot_api"], fn_sig

    # Private helper must have zero execute grants for non-superusers.
    priv_roles = db.execute(
        """
        SELECT array_agg(rolname ORDER BY rolname)
        FROM pg_roles
        WHERE not rolsuper
          AND rolname <> 'postgres'
          AND has_function_privilege(
              oid,
              'private.reconcile_one_expired_pending_order(public.orders,timestamp with time zone,text)',
              'EXECUTE'
          )
        """
    ).fetchone()[0]
    assert priv_roles is None

    with psycopg.connect(_api_db_url()) as api_conn:
        for bad_limit in (0, -5, 1001):
            with pytest.raises(InvalidParameterValue):
                api_conn.execute("SELECT public.expire_stale_pending_orders(%s)", (bad_limit,))
            api_conn.rollback()


def test_expiry_sweep_lifecycle_provenance_and_financial_safeguards(
    db, payment_accounts, expiry_order_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    api_url = _api_db_url()

    # 1. Non-expired pending order -> unchanged
    oid_future, pid_future = expiry_order_factory(
        cust_id, expires_at="future", quantity=3, stock=10
    )
    # 2. Expired unpaid order with verified provenance -> cancelled + stock restored once
    oid_verified, pid_verified = expiry_order_factory(
        cust_id, expires_at="expired", quantity=3, stock=7, with_created_audit=True
    )
    # 3. Legacy expired order without order.created audit provenance -> cancelled, NO stock inflation
    oid_legacy, pid_legacy = expiry_order_factory(
        cust_id, expires_at="expired", quantity=4, stock=5, with_created_audit=False
    )
    # 4. Expired order with failed payment -> eligible to expire + stock restored
    oid_failed_pay, pid_failed_pay = expiry_order_factory(
        cust_id, expires_at="expired", quantity=2, stock=8, with_created_audit=True
    )
    db.execute(
        """
        INSERT INTO public.payments (order_id, customer_id, amount, currency, status, failure_reason, client_request_id, request_fingerprint)
        VALUES (%s, %s, 500.00, 'INR', 'failed', 'card_declined', %s, %s)
        """,
        (UUID(oid_failed_pay), UUID(cust_id), uuid4(), b"\x00" * 32),
    )
    # 5. Expired pending order with succeeded payment inconsistency -> preserved untouched
    oid_paid_inconsistency, pid_paid = expiry_order_factory(
        cust_id, expires_at="expired", quantity=2, stock=6, with_created_audit=True
    )
    db.execute(
        """
        INSERT INTO public.payments (order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint)
        VALUES (%s, %s, 500.00, 'INR', 'succeeded', %s, %s)
        """,
        (UUID(oid_paid_inconsistency), UUID(cust_id), uuid4(), b"\x00" * 32),
    )
    # 6. Already confirmed/delivered/cancelled orders -> never touched
    oid_confirmed, pid_confirmed = expiry_order_factory(
        cust_id, status="confirmed", expires_at="expired", quantity=1, stock=9
    )

    with psycopg.connect(api_url) as api_conn:
        first_count = api_conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]
        api_conn.commit()
        assert first_count >= 3

        # Repeated sweep is a safe no-op for already reconciled orders
        second_count = api_conn.execute("SELECT public.expire_stale_pending_orders(100)").fetchone()[0]
        api_conn.commit()
        assert second_count == 0

    assert db.execute("SELECT status FROM public.orders WHERE id = %s", (UUID(oid_future),)).fetchone()[0] == "pending"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_future),)).fetchone()[0] == 10

    row_verified = db.execute(
        "SELECT status, stock_restored_at FROM public.orders WHERE id = %s",
        (UUID(oid_verified),),
    ).fetchone()
    assert row_verified[0] == "cancelled"
    assert row_verified[1] is not None
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_verified),)).fetchone()[0] == 10

    row_legacy = db.execute(
        "SELECT status, stock_restored_at FROM public.orders WHERE id = %s",
        (UUID(oid_legacy),),
    ).fetchone()
    assert row_legacy[0] == "cancelled"
    assert row_legacy[1] is None
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_legacy),)).fetchone()[0] == 5

    assert db.execute("SELECT status FROM public.orders WHERE id = %s", (UUID(oid_failed_pay),)).fetchone()[0] == "cancelled"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_failed_pay),)).fetchone()[0] == 10

    assert db.execute("SELECT status, stock_restored_at FROM public.orders WHERE id = %s", (UUID(oid_paid_inconsistency),)).fetchone() == ("pending", None)
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_paid),)).fetchone()[0] == 6

    assert db.execute("SELECT status FROM public.orders WHERE id = %s", (UUID(oid_confirmed),)).fetchone()[0] == "confirmed"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_confirmed),)).fetchone()[0] == 9

    # Verify system audit integrity
    verified_audit = db.execute(
        """
        SELECT actor_id, actor_type, metadata
        FROM public.audit_logs
        WHERE action = 'order.expired_reconciled' AND metadata->>'order_id' = %s
        """,
        (oid_verified,),
    ).fetchone()
    assert verified_audit is not None
    assert verified_audit[0] is None
    assert verified_audit[1] == "system"
    assert verified_audit[2]["stock_restored"] is True
    assert "stock_restoration_skipped_reason" not in verified_audit[2]

    legacy_audit = db.execute(
        """
        SELECT actor_id, actor_type, metadata
        FROM public.audit_logs
        WHERE action = 'order.expired_reconciled' AND metadata->>'order_id' = %s
        """,
        (oid_legacy,),
    ).fetchone()
    assert legacy_audit is not None
    assert legacy_audit[0] is None
    assert legacy_audit[1] == "system"
    assert legacy_audit[2]["stock_restored"] is False
    assert legacy_audit[2]["stock_restoration_skipped_reason"] == "unverified_reservation_provenance"


def test_expiry_batch_limit_and_exact_boundary(db, payment_accounts, expiry_order_factory):
    cust_id, _ = payment_accounts["customer_a"]
    api_url = _api_db_url()

    # Exact boundary: expires_at <= clock_timestamp()
    oid_1, _ = expiry_order_factory(cust_id, expires_at=datetime.now(timezone.utc) - timedelta(seconds=30))
    oid_2, _ = expiry_order_factory(cust_id, expires_at=datetime.now(timezone.utc) - timedelta(seconds=20))
    oid_3, _ = expiry_order_factory(cust_id, expires_at=datetime.now(timezone.utc) - timedelta(seconds=10))

    with psycopg.connect(api_url) as api_conn:
        c1 = api_conn.execute("SELECT public.expire_stale_pending_orders(2)").fetchone()[0]
        api_conn.commit()
        assert c1 == 2
        c2 = api_conn.execute("SELECT public.expire_stale_pending_orders(2)").fetchone()[0]
        api_conn.commit()
        assert c2 == 1

    for oid in (oid_1, oid_2, oid_3):
        assert db.execute("SELECT status FROM public.orders WHERE id = %s", (UUID(oid),)).fetchone()[0] == "cancelled"


def test_concurrent_sweeps_and_lock_contention_skip_locked(
    db, payment_accounts, expiry_order_factory
):
    cust_id, _ = payment_accounts["customer_a"]
    api_url = _api_db_url()
    admin_url = _admin_db_url()

    oid_locked, pid_locked = expiry_order_factory(cust_id, expires_at="expired", quantity=3, stock=10)
    oid_free, pid_free = expiry_order_factory(cust_id, expires_at="expired", quantity=2, stock=10)

    # Hold FOR UPDATE lock on oid_locked in admin_conn while sweep runs
    with psycopg.connect(admin_url) as lock_conn:
        lock_conn.execute("SELECT id FROM public.orders WHERE id = %s FOR UPDATE", (UUID(oid_locked),)).fetchone()
        with psycopg.connect(api_url) as api_conn:
            # SKIP LOCKED processes oid_free without blocking on oid_locked
            count = api_conn.execute("SELECT public.expire_stale_pending_orders(10)").fetchone()[0]
            api_conn.commit()
            assert count == 1
        lock_conn.rollback()

    assert db.execute("SELECT status FROM public.orders WHERE id = %s", (UUID(oid_free),)).fetchone()[0] == "cancelled"
    assert db.execute("SELECT status FROM public.orders WHERE id = %s", (UUID(oid_locked),)).fetchone()[0] == "pending"

    # Concurrent sweeps on oid_locked: exactly one worker restores stock
    barrier = threading.Barrier(4)

    def _run_sweep():
        with psycopg.connect(api_url) as c:
            barrier.wait(timeout=5)
            n = c.execute("SELECT public.expire_stale_pending_orders(10)").fetchone()[0]
            c.commit()
            return n

    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(lambda _: _run_sweep(), range(4)))

    assert sum(counts) == 1
    assert db.execute("SELECT status FROM public.orders WHERE id = %s", (UUID(oid_locked),)).fetchone()[0] == "cancelled"
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_locked),)).fetchone()[0] == 13


def test_lazy_payment_expiry_persists_reconciliation_despite_409_and_supports_rollback(
    client: TestClient, db, payment_accounts, expiry_order_factory, monkeypatch
):
    from app.core.config import settings

    cust_id, cust_headers = payment_accounts["customer_a"]
    api_url = _api_db_url()

    oid_lazy, pid_lazy = expiry_order_factory(
        cust_id, expires_at="expired", quantity=3, stock=7, with_created_audit=True
    )

    monkeypatch.setattr(settings, "order_expiry_sweep_enabled", False)
    resp = client.post(
        f"/orders/{oid_lazy}/payments",
        headers=cust_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert resp.status_code == 409, resp.text
    assert resp.headers.get("cache-control") == "no-store"
    assert resp.json()["detail"] == "Order has expired."

    # Reconciliation committed despite HTTP 409 response!
    row = db.execute(
        "SELECT status, stock_restored_at FROM public.orders WHERE id = %s",
        (UUID(oid_lazy),),
    ).fetchone()
    assert row[0] == "cancelled"
    assert row[1] is not None
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_lazy),)).fetchone()[0] == 10
    assert db.execute("SELECT count(*) FROM public.payments WHERE order_id = %s", (UUID(oid_lazy),)).fetchone()[0] == 0

    audit = db.execute(
        """
        SELECT actor_id, actor_type, metadata
        FROM public.audit_logs
        WHERE action = 'order.expired_reconciled' AND metadata->>'order_id' = %s
        """,
        (oid_lazy,),
    ).fetchone()
    assert audit is not None
    assert audit[0] is None
    assert audit[1] == "system"
    assert audit[2]["stock_restored"] is True
    assert audit[2]["reason"] == "lazy_payment_expiry"

    # Transaction rollback test: rolling back leaves order, stock, and audit untouched
    oid_rb, pid_rb = expiry_order_factory(
        cust_id, expires_at="expired", quantity=2, stock=5, with_created_audit=True
    )
    with psycopg.connect(api_url) as api_conn:
        reconciled = api_conn.execute(
            "SELECT public.expire_pending_order_for_payment(%s::uuid, %s::uuid)",
            (UUID(cust_id), UUID(oid_rb)),
        ).fetchone()[0]
        assert reconciled is True
        api_conn.rollback()

    assert db.execute("SELECT status, stock_restored_at FROM public.orders WHERE id = %s", (UUID(oid_rb),)).fetchone() == ("pending", None)
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (UUID(pid_rb),)).fetchone()[0] == 5
    assert db.execute(
        "SELECT count(*) FROM public.audit_logs WHERE action = 'order.expired_reconciled' AND metadata->>'order_id' = %s",
        (oid_rb,),
    ).fetchone()[0] == 0
