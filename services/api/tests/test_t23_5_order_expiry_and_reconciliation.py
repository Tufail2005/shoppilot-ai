"""Phase 23 (T-23.5) PostgreSQL tests for order expiry and historical reconciliation."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest
from psycopg.errors import InsufficientPrivilege

from tests.test_cart_and_orders import isolated_products, purchase_accounts  # noqa: F401
from tests.test_admin_overview import db  # noqa: F401

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]

FP_VALID = b"\xcc" * 32


def _admin_conn():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


def _api_conn():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def _create_user(cur, role: str = "customer") -> uuid.UUID:
    uid = uuid.uuid4()
    cur.execute(
        "insert into auth.users (id, email, raw_user_meta_data) values (%s, %s, '{}'::jsonb)",
        (uid, f"t23_5_{uid}@example.com"),
    )
    if role != "customer":
        cur.execute("update public.profiles set role = %s where id = %s", (role, uid))
    return uid


def _create_product(cur, *, stock: int = 20, price: str = "199.90", currency: str = "INR") -> uuid.UUID:
    sku = f"T235-{uuid.uuid4().hex[:10]}"
    return cur.execute(
        "insert into public.products (sku, name, price, stock, currency) "
        "values (%s, %s, %s, %s, %s) returning id",
        (sku, f"Product {sku}", Decimal(price), stock, currency),
    ).fetchone()[0]


def _create_order(
    cur,
    customer_id: uuid.UUID,
    *,
    status: str = "pending",
    total: str = "199.90",
    currency: str = "INR",
    created_at: datetime | None = None,
    expires_at: datetime | None = None,
    stock_restored_at: datetime | None = None,
) -> uuid.UUID:
    ts = created_at or datetime.now(timezone.utc)
    return cur.execute(
        "insert into public.orders "
        "(customer_id, status, total, currency, created_at, expires_at, stock_restored_at) "
        "values (%s, %s, %s, %s, %s, %s, %s) returning id",
        (customer_id, status, Decimal(total), currency, ts, expires_at, stock_restored_at),
    ).fetchone()[0]


def _add_item(cur, order_id: uuid.UUID, product_id: uuid.UUID, quantity: int, price: str = "199.90") -> None:
    cur.execute(
        "insert into public.order_items (order_id, product_id, quantity, price) values (%s, %s, %s, %s)",
        (order_id, product_id, quantity, Decimal(price)),
    )


def _add_created_audit(cur, customer_id: uuid.UUID, order_id: uuid.UUID, item_count: int = 1) -> None:
    cur.execute(
        "insert into public.audit_logs (actor_id, actor_type, action, resource, metadata) "
        "values (%s, 'customer', 'order.created', 'public.orders', %s::jsonb)",
        (
            customer_id,
            json.dumps(
                {
                    "order_id": str(order_id),
                    "status": "pending",
                    "mode": "buy_now",
                    "item_count": item_count,
                }
            ),
        ),
    )


def _add_payment(
    cur,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
    *,
    amount: str,
    currency: str,
    status: str,
    failure_reason: str | None = None,
) -> uuid.UUID:
    return cur.execute(
        "insert into public.payments "
        "(order_id, customer_id, amount, currency, status, failure_reason, client_request_id, request_fingerprint) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s) returning id",
        (order_id, customer_id, Decimal(amount), currency, status, failure_reason, uuid.uuid4(), FP_VALID),
    ).fetchone()[0]


def test_new_order_sets_30_min_expiry_and_idempotent_replay_preserves_it(
    db, client, purchase_accounts, isolated_products
):
    prod_id, _ = isolated_products(name="T23.5 Jacket", price="299.00", stock=10)
    _, cust_headers = purchase_accounts["customer"]

    # Arbitrary expires_at from client/AI is rejected
    bad_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": prod_id, "quantity": 2}],
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
        },
    )
    assert bad_resp.status_code == 422

    req_id = str(uuid.uuid4())
    create_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": prod_id, "quantity": 2, "expected_price": "299.00"}],
            "client_request_id": req_id,
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    order_id = create_resp.json()["id"]

    created_at, expires_at, restored_at = db.execute(
        "select created_at, expires_at, stock_restored_at from public.orders where id = %s",
        (order_id,),
    ).fetchone()
    assert expires_at is not None
    assert expires_at - created_at == timedelta(minutes=30)
    assert restored_at is None
    assert db.execute("select stock from public.products where id = %s", (prod_id,)).fetchone()[0] == 8

    # Replay with same client_request_id preserves original expires_at and does not deduct stock again
    replay_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": prod_id, "quantity": 2, "expected_price": "299.00"}],
            "client_request_id": req_id,
        },
    )
    assert replay_resp.status_code == 200, replay_resp.text
    assert replay_resp.json()["id"] == order_id

    replay_created, replay_expires = db.execute(
        "select created_at, expires_at from public.orders where id = %s",
        (order_id,),
    ).fetchone()
    assert replay_created == created_at
    assert replay_expires == expires_at
    assert db.execute("select stock from public.products where id = %s", (prod_id,)).fetchone()[0] == 8

    # Cart mode also sets expires_at = created_at + 30m
    cart_add = client.post("/cart/items", headers=cust_headers, json={"product_id": prod_id, "quantity": 1})
    assert cart_add.status_code in (200, 201)
    cart_order = client.post(
        "/orders",
        headers=cust_headers,
        json={"mode": "cart", "items": [{"product_id": prod_id, "quantity": 1}]},
    )
    assert cart_order.status_code == 201, cart_order.text
    c_created, c_expires = db.execute(
        "select created_at, expires_at from public.orders where id = %s",
        (cart_order.json()["id"],),
    ).fetchone()
    assert c_expires - c_created == timedelta(minutes=30)
    assert db.execute("select stock from public.products where id = %s", (prod_id,)).fetchone()[0] == 7


def test_reconciliation_handles_all_historical_cases_atomically():
    now = datetime.now(timezone.utc)
    with _admin_conn() as conn:
        with conn.transaction():
            customer = _create_user(conn, "customer")
            prod_a = _create_product(conn, stock=10, price="100.00")
            prod_b = _create_product(conn, stock=15, price="250.00")
            prod_legacy = _create_product(conn, stock=30, price="25.00")
            prod_restored = _create_product(conn, stock=40, price="50.00")
            prod_paid = _create_product(conn, stock=12, price="150.00")
            prod_active = _create_product(conn, stock=25, price="80.00")

            # 1. Expired unpaid order with verified provenance & multiple products/quantities
            o_verified_exp = _create_order(
                conn, customer, status="pending", total="800.00", currency="INR",
                created_at=now - timedelta(hours=2), expires_at=None,
            )
            _add_item(conn, o_verified_exp, prod_a, 3, "100.00")
            _add_item(conn, o_verified_exp, prod_b, 2, "250.00")
            _add_created_audit(conn, customer, o_verified_exp, item_count=2)
            _add_payment(
                conn, o_verified_exp, customer, amount="800.00", currency="INR",
                status="failed", failure_reason="card_declined",
            )

            # 2. Expired unpaid order already marked stock_restored_at -> cancel without double-restoring stock
            already_restored_ts = now - timedelta(minutes=10)
            o_already_restored = _create_order(
                conn, customer, status="pending", total="50.00", currency="INR",
                created_at=now - timedelta(hours=1), expires_at=None,
                stock_restored_at=already_restored_ts,
            )
            _add_item(conn, o_already_restored, prod_restored, 4, "50.00")
            _add_created_audit(conn, customer, o_already_restored, item_count=1)

            # 3. Expired legacy order WITHOUT order.created provenance -> cancel WITHOUT inflating stock
            o_legacy_exp = _create_order(
                conn, customer, status="pending", total="25.00", currency="USD",
                created_at=now - timedelta(days=5), expires_at=None,
            )
            _add_item(conn, o_legacy_exp, prod_legacy, 2, "25.00")

            # 4. Expired pending order WITH succeeded payment -> NOT cancelled, NOT restored
            o_paid_exp = _create_order(
                conn, customer, status="pending", total="150.00", currency="INR",
                created_at=now - timedelta(hours=3), expires_at=None,
            )
            _add_item(conn, o_paid_exp, prod_paid, 1, "150.00")
            _add_created_audit(conn, customer, o_paid_exp, item_count=1)
            _add_payment(conn, o_paid_exp, customer, amount="150.00", currency="INR", status="succeeded")

            # 5. Non-expired pending order -> backfills expires_at, stays pending, no stock change
            o_active_pending = _create_order(
                conn, customer, status="pending", total="80.00", currency="INR",
                created_at=now - timedelta(minutes=5), expires_at=None,
            )
            _add_item(conn, o_active_pending, prod_active, 1, "80.00")
            _add_created_audit(conn, customer, o_active_pending, item_count=1)

            # 6. Non-pending aged orders -> preserved untouched
            non_pending = {}
            for st in ("confirmed", "processing", "shipped", "delivered", "cancelled", "refunded"):
                non_pending[st] = _create_order(
                    conn, customer, status=st, total="42.50", currency="USD",
                    created_at=now - timedelta(days=30), expires_at=None,
                )

            reconciled_first = conn.execute(
                "select private.reconcile_expired_pending_orders(%s)", (now,)
            ).fetchone()[0]
            assert reconciled_first == 3

            # Verify verified expired order
            st1, exp1, res1 = conn.execute(
                "select status::text, expires_at, stock_restored_at from public.orders where id = %s",
                (o_verified_exp,),
            ).fetchone()
            assert st1 == "cancelled"
            assert exp1 == (now - timedelta(hours=2)) + timedelta(minutes=30)
            assert res1 == now
            assert conn.execute("select stock from public.products where id = %s", (prod_a,)).fetchone()[0] == 13
            assert conn.execute("select stock from public.products where id = %s", (prod_b,)).fetchone()[0] == 17

            # Verify already-restored order did NOT increment stock
            st2, res2 = conn.execute(
                "select status::text, stock_restored_at from public.orders where id = %s",
                (o_already_restored,),
            ).fetchone()
            assert st2 == "cancelled"
            assert res2 == already_restored_ts
            assert conn.execute("select stock from public.products where id = %s", (prod_restored,)).fetchone()[0] == 40

            # Verify legacy unverified order did NOT increment stock or set stock_restored_at
            st3, res3 = conn.execute(
                "select status::text, stock_restored_at from public.orders where id = %s",
                (o_legacy_exp,),
            ).fetchone()
            assert st3 == "cancelled"
            assert res3 is None
            assert conn.execute("select stock from public.products where id = %s", (prod_legacy,)).fetchone()[0] == 30

            # Verify succeeded-payment edge case is NOT cancelled or restored
            st4, exp4, res4 = conn.execute(
                "select status::text, expires_at, stock_restored_at from public.orders where id = %s",
                (o_paid_exp,),
            ).fetchone()
            assert st4 == "pending"
            assert exp4 == (now - timedelta(hours=3)) + timedelta(minutes=30)
            assert res4 is None
            assert conn.execute("select stock from public.products where id = %s", (prod_paid,)).fetchone()[0] == 12

            # Verify non-expired pending order received expiry without cancellation
            st5, exp5, res5 = conn.execute(
                "select status::text, expires_at, stock_restored_at from public.orders where id = %s",
                (o_active_pending,),
            ).fetchone()
            assert st5 == "pending"
            assert exp5 == (now - timedelta(minutes=5)) + timedelta(minutes=30)
            assert res5 is None
            assert conn.execute("select stock from public.products where id = %s", (prod_active,)).fetchone()[0] == 25

            # Verify all non-pending orders preserved untouched
            for st, oid in non_pending.items():
                got_st, got_total, got_curr, got_exp, got_res = conn.execute(
                    "select status::text, total, currency, expires_at, stock_restored_at "
                    "from public.orders where id = %s",
                    (oid,),
                ).fetchone()
                assert (got_st, got_total, got_curr, got_exp, got_res) == (st, Decimal("42.50"), "USD", None, None)

            # Verify system audit events
            audits = conn.execute(
                "select actor_id, actor_type::text, resource, metadata "
                "from public.audit_logs "
                "where action = 'order.expired_reconciled' "
                "  and (metadata->>'order_id')::uuid = any(%s) "
                "order by metadata->>'order_id'",
                ([o_verified_exp, o_already_restored, o_legacy_exp, o_paid_exp, o_active_pending],),
            ).fetchall()
            assert len(audits) == 3
            by_order = {row[3]["order_id"]: row for row in audits}
            for actor_id, actor_type, resource, _ in audits:
                assert actor_id is None
                assert actor_type == "system"
                assert resource == "public.orders"
            assert by_order[str(o_verified_exp)][3]["stock_restored"] is True
            assert by_order[str(o_already_restored)][3]["stock_restored"] is False
            assert by_order[str(o_already_restored)][3]["stock_restoration_skipped_reason"] == "already_restored"
            assert by_order[str(o_legacy_exp)][3]["stock_restored"] is False
            assert by_order[str(o_legacy_exp)][3]["stock_restoration_skipped_reason"] == "unverified_reservation_provenance"

            # Repeated reconciliation is a strict no-op
            reconciled_second = conn.execute(
                "select private.reconcile_expired_pending_orders(%s)", (now,)
            ).fetchone()[0]
            assert reconciled_second == 0
            assert conn.execute("select stock from public.products where id = %s", (prod_a,)).fetchone()[0] == 13
            assert conn.execute("select stock from public.products where id = %s", (prod_b,)).fetchone()[0] == 17
            assert conn.execute(
                "select count(*) from public.audit_logs "
                "where action = 'order.expired_reconciled' and (metadata->>'order_id')::uuid = any(%s)",
                ([o_verified_exp, o_already_restored, o_legacy_exp],),
            ).fetchone()[0] == 3

            raise psycopg.Rollback()


def test_reconciliation_rollback_leaves_no_partial_state():
    now = datetime.now(timezone.utc)
    with _admin_conn() as conn:
        with conn.transaction():
            customer = _create_user(conn, "customer")
            prod = _create_product(conn, stock=10, price="120.00")
            oid = _create_order(
                conn, customer, status="pending", total="120.00", currency="INR",
                created_at=now - timedelta(hours=1), expires_at=None,
            )
            _add_item(conn, oid, prod, 2, "120.00")
            _add_created_audit(conn, customer, oid, item_count=1)

        try:
            with conn.transaction():
                conn.execute("select private.reconcile_expired_pending_orders(%s)", (now,))
                assert conn.execute("select stock from public.products where id = %s", (prod,)).fetchone()[0] == 12
                raise RuntimeError("simulated failure")
        except RuntimeError:
            pass

        # All changes rolled back cleanly
        st, exp, res = conn.execute(
            "select status::text, expires_at, stock_restored_at from public.orders where id = %s",
            (oid,),
        ).fetchone()
        assert (st, exp, res) == ("pending", None, None)
        assert conn.execute("select stock from public.products where id = %s", (prod,)).fetchone()[0] == 10
        assert conn.execute(
            "select count(*) from public.audit_logs "
            "where action = 'order.expired_reconciled' and metadata->>'order_id' = %s",
            (str(oid),),
        ).fetchone()[0] == 0

        # Cleanup committed fixture
        with conn.transaction():
            conn.execute("delete from public.audit_logs where metadata->>'order_id' = %s", (str(oid),))
            conn.execute("delete from public.orders where id = %s", (oid,))
            conn.execute("delete from public.products where id = %s", (prod,))
            conn.execute("delete from auth.users where id = %s", (customer,))


def test_reconciliation_function_ownership_and_least_privilege():
    with _admin_conn() as conn:
        row = conn.execute(
            "select pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig "
            "from pg_proc p "
            "join pg_namespace n on n.oid = p.pronamespace "
            "where n.nspname = 'private' and p.proname = 'reconcile_expired_pending_orders'"
        ).fetchone()
        assert row is not None
        owner, secdef, proconfig = row
        assert owner == "postgres"
        assert secdef is True
        assert 'search_path=""' in (proconfig or [])

        for role in ("public", "anon", "authenticated", "shoppilot_api"):
            has_exec = conn.execute(
                "select has_function_privilege(%s, 'private.reconcile_expired_pending_orders(timestamptz)', 'EXECUTE')",
                (role,),
            ).fetchone()[0]
            assert has_exec is False, f"{role} must not have EXECUTE on private.reconcile_expired_pending_orders"

    with _api_conn() as api:
        with pytest.raises(InsufficientPrivilege):
            api.execute("select private.reconcile_expired_pending_orders()")
        api.rollback()
        with pytest.raises(InsufficientPrivilege):
            api.execute("update public.orders set expires_at = now()")
        api.rollback()
