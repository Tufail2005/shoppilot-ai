"""Phase 23 (T-23.1) PostgreSQL acceptance tests for commerce lifecycle schema."""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]

FP_VALID = b"\xaa" * 32
FP_SHORT = b"\xaa" * 31
FP_LONG = b"\xaa" * 33


def _admin_conn():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


def _api_conn():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def _create_user(cur, role: str = "customer") -> uuid.UUID:
    uid = uuid.uuid4()
    cur.execute(
        "insert into auth.users (id, email, raw_user_meta_data) "
        "values (%s, %s, '{}'::jsonb)",
        (uid, f"t23_1_{uid}@example.com"),
    )
    if role != "customer":
        cur.execute("update public.profiles set role = %s where id = %s", (role, uid))
    return uid


def _create_order(
    cur,
    customer_id: uuid.UUID,
    *,
    status: str = "pending",
    total: str = "199.90",
    currency: str = "INR",
) -> uuid.UUID:
    return cur.execute(
        "insert into public.orders (customer_id, status, total, currency) "
        "values (%s, %s, %s, %s) returning id",
        (customer_id, status, total, currency),
    ).fetchone()[0]


def _create_ticket(
    cur, customer_id: uuid.UUID, order_id: uuid.UUID | None
) -> uuid.UUID:
    return cur.execute(
        "insert into public.tickets (customer_id, order_id, subject) "
        "values (%s, %s, 'T-23.1 return ticket') returning id",
        (customer_id, order_id),
    ).fetchone()[0]


def test_schema_columns_and_types():
    with _admin_conn() as conn:
        order_cols = dict(
            conn.execute(
                "select column_name, data_type from information_schema.columns "
                "where table_schema='public' and table_name='orders' "
                "and column_name in ('expires_at', 'stock_restored_at')"
            ).fetchall()
        )
        assert order_cols == {
            "expires_at": "timestamp with time zone",
            "stock_restored_at": "timestamp with time zone",
        }

        payment_cols = dict(
            conn.execute(
                "select column_name, data_type from information_schema.columns "
                "where table_schema='public' and table_name='payments'"
            ).fetchall()
        )
        assert payment_cols == {
            "id": "uuid",
            "order_id": "uuid",
            "customer_id": "uuid",
            "amount": "numeric",
            "currency": "text",
            "status": "text",
            "failure_reason": "text",
            "client_request_id": "uuid",
            "request_fingerprint": "bytea",
            "created_at": "timestamp with time zone",
        }

        return_cols = dict(
            conn.execute(
                "select column_name, data_type from information_schema.columns "
                "where table_schema='public' and table_name='returns'"
            ).fetchall()
        )
        assert return_cols == {
            "id": "uuid",
            "order_id": "uuid",
            "customer_id": "uuid",
            "ticket_id": "uuid",
            "reason": "text",
            "status": "text",
            "inventory_disposition": "text",
            "restocked_at": "timestamp with time zone",
            "client_request_id": "uuid",
            "request_fingerprint": "bytea",
            "created_at": "timestamp with time zone",
            "updated_at": "timestamp with time zone",
        }

        refund_cols = dict(
            conn.execute(
                "select column_name, data_type from information_schema.columns "
                "where table_schema='shoppilot_ticket' and table_name='refund_decisions' "
                "and column_name in ('settlement', 'settled_at', 'settlement_ref')"
            ).fetchall()
        )
        assert refund_cols == {
            "settlement": "text",
            "settled_at": "timestamp with time zone",
            "settlement_ref": "text",
        }


def test_payments_constraints_fks_and_uniqueness():
    with _admin_conn() as conn:
        with conn.transaction(force_rollback=True):
            cur = conn.cursor()
            cust_a = _create_user(cur)
            cust_b = _create_user(cur)
            order_a = _create_order(cur, cust_a, total="199.90", currency="INR")
            order_usd = _create_order(cur, cust_a, total="25.00", currency="USD")

            # Valid succeeded payment.
            req_1 = uuid.uuid4()
            cur.execute(
                "insert into public.payments "
                "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                "values (%s, %s, 199.90, 'INR', 'succeeded', %s, %s)",
                (order_a, cust_a, req_1, FP_VALID),
            )

            # Duplicate (customer_id, client_request_id) rejected.
            with pytest.raises(psycopg.errors.UniqueViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 199.90, 'INR', 'failed', %s, %s)",
                        (order_a, cust_a, req_1, FP_VALID),
                    )

            # Second succeeded payment on same order rejected.
            with pytest.raises(psycopg.errors.UniqueViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 199.90, 'INR', 'succeeded', %s, %s)",
                        (order_a, cust_a, uuid.uuid4(), FP_VALID),
                    )

            # Cross-customer order/customer mismatch rejected.
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 199.90, 'INR', 'pending', %s, %s)",
                        (order_a, cust_b, uuid.uuid4(), FP_VALID),
                    )

            # Non-existent order FK rejected.
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 199.90, 'INR', 'pending', %s, %s)",
                        (uuid.uuid4(), cust_a, uuid.uuid4(), FP_VALID),
                    )

            # Currency mismatch with order rejected.
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 25.00, 'INR', 'pending', %s, %s)",
                        (order_usd, cust_a, uuid.uuid4(), FP_VALID),
                    )

            # Invalid currency rejected.
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 25.00, 'EUR', 'pending', %s, %s)",
                        (order_usd, cust_a, uuid.uuid4(), FP_VALID),
                    )

            # Invalid monetary amounts rejected (zero, negative, NaN, Infinity, -Infinity).
            for bad_amount in ("0", "-10.00", "NaN", "Infinity", "-Infinity"):
                with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.NumericValueOutOfRange)):
                    with conn.transaction():
                        cur.execute(
                            "insert into public.payments "
                            "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                            "values (%s, %s, %s, 'USD', 'pending', %s, %s)",
                            (order_usd, cust_a, bad_amount, uuid.uuid4(), FP_VALID),
                        )

            # Invalid status rejected.
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 25.00, 'USD', 'captured', %s, %s)",
                        (order_usd, cust_a, uuid.uuid4(), FP_VALID),
                    )

            # Invalid fingerprint lengths rejected.
            for bad_fp in (FP_SHORT, FP_LONG):
                with pytest.raises(psycopg.errors.CheckViolation):
                    with conn.transaction():
                        cur.execute(
                            "insert into public.payments "
                            "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                            "values (%s, %s, 25.00, 'USD', 'pending', %s, %s)",
                            (order_usd, cust_a, uuid.uuid4(), bad_fp),
                        )


def test_returns_constraints_fks_and_partial_unique_index():
    with _admin_conn() as conn:
        with conn.transaction(force_rollback=True):
            cur = conn.cursor()
            cust_a = _create_user(cur)
            cust_b = _create_user(cur)
            order_a = _create_order(cur, cust_a, status="delivered")
            order_a2 = _create_order(cur, cust_a, status="delivered")
            ticket_a = _create_ticket(cur, cust_a, order_a)
            ticket_a2 = _create_ticket(cur, cust_a, order_a2)
            ticket_b = _create_ticket(cur, cust_b, None)

            # Cross-customer order/customer rejected.
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.returns "
                        "(order_id, customer_id, reason, client_request_id, request_fingerprint) "
                        "values (%s, %s, 'Damaged', %s, %s)",
                        (order_a, cust_b, uuid.uuid4(), FP_VALID),
                    )

            # Ticket belonging to different order rejected.
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.returns "
                        "(order_id, customer_id, ticket_id, reason, client_request_id, request_fingerprint) "
                        "values (%s, %s, %s, 'Damaged', %s, %s)",
                        (order_a, cust_a, ticket_a2, uuid.uuid4(), FP_VALID),
                    )

            # Ticket belonging to different customer rejected.
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.returns "
                        "(order_id, customer_id, ticket_id, reason, client_request_id, request_fingerprint) "
                        "values (%s, %s, %s, 'Damaged', %s, %s)",
                        (order_a, cust_a, ticket_b, uuid.uuid4(), FP_VALID),
                    )

            # Invalid fingerprint, status, disposition, and restocked_at shape rejected.
            for bad_fp in (FP_SHORT, FP_LONG):
                with pytest.raises(psycopg.errors.CheckViolation):
                    with conn.transaction():
                        cur.execute(
                            "insert into public.returns "
                            "(order_id, customer_id, reason, client_request_id, request_fingerprint) "
                            "values (%s, %s, 'Damaged', %s, %s)",
                            (order_a, cust_a, uuid.uuid4(), bad_fp),
                        )

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.returns "
                        "(order_id, customer_id, reason, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 'Damaged', 'unknown', %s, %s)",
                        (order_a, cust_a, uuid.uuid4(), FP_VALID),
                    )

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.returns "
                        "(order_id, customer_id, reason, inventory_disposition, client_request_id, request_fingerprint) "
                        "values (%s, %s, 'Damaged', 'restocked', %s, %s)",
                        (order_a, cust_a, uuid.uuid4(), FP_VALID),
                    )

            # Valid rejected return allows a subsequent requested return on the same order.
            req_rej = uuid.uuid4()
            cur.execute(
                "insert into public.returns "
                "(order_id, customer_id, ticket_id, reason, status, client_request_id, request_fingerprint) "
                "values (%s, %s, %s, 'Wrong reason', 'rejected', %s, %s)",
                (order_a, cust_a, ticket_a, req_rej, FP_VALID),
            )

            # Duplicate (customer_id, client_request_id) rejected.
            with pytest.raises(psycopg.errors.UniqueViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.returns "
                        "(order_id, customer_id, ticket_id, reason, client_request_id, request_fingerprint) "
                        "values (%s, %s, %s, 'Retry', %s, %s)",
                        (order_a2, cust_a, ticket_a2, req_rej, FP_VALID),
                    )

            # Active requested return succeeds, and second active return on same order is blocked.
            cur.execute(
                "insert into public.returns "
                "(order_id, customer_id, ticket_id, reason, status, client_request_id, request_fingerprint) "
                "values (%s, %s, %s, 'Damaged item', 'requested', %s, %s)",
                (order_a, cust_a, ticket_a, uuid.uuid4(), FP_VALID),
            )
            with pytest.raises(psycopg.errors.UniqueViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into public.returns "
                        "(order_id, customer_id, ticket_id, reason, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, %s, 'Duplicate active', 'requested', %s, %s)",
                        (order_a, cust_a, ticket_a, uuid.uuid4(), FP_VALID),
                    )


def test_concurrent_payment_and_return_uniqueness():
    with _admin_conn() as setup_conn:
        with setup_conn.transaction():
            cust = _create_user(setup_conn.cursor())
            order_pay = _create_order(setup_conn.cursor(), cust, status="pending", total="300.00")
            order_ret = _create_order(setup_conn.cursor(), cust, status="delivered", total="300.00")

    try:
        barrier = threading.Barrier(2)
        results: list[str] = []
        lock = threading.Lock()

        def _insert_payment(req_id: uuid.UUID):
            with _admin_conn() as c:
                try:
                    barrier.wait(timeout=5)
                    c.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 300.00, 'INR', 'succeeded', %s, %s)",
                        (order_pay, cust, req_id, FP_VALID),
                    )
                    c.commit()
                    with lock:
                        results.append("ok")
                except psycopg.errors.UniqueViolation:
                    c.rollback()
                    with lock:
                        results.append("unique_violation")

        t1 = threading.Thread(target=_insert_payment, args=(uuid.uuid4(),))
        t2 = threading.Thread(target=_insert_payment, args=(uuid.uuid4(),))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert sorted(results) == ["ok", "unique_violation"]

        # Concurrent active return inserts on the same delivered order.
        barrier_ret = threading.Barrier(2)
        ret_results: list[str] = []

        def _insert_return(req_id: uuid.UUID):
            with _admin_conn() as c:
                try:
                    barrier_ret.wait(timeout=5)
                    c.execute(
                        "insert into public.returns "
                        "(order_id, customer_id, reason, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 'Concurrent return', 'requested', %s, %s)",
                        (order_ret, cust, req_id, FP_VALID),
                    )
                    c.commit()
                    with lock:
                        ret_results.append("ok")
                except psycopg.errors.UniqueViolation:
                    c.rollback()
                    with lock:
                        ret_results.append("unique_violation")

        r1 = threading.Thread(target=_insert_return, args=(uuid.uuid4(),))
        r2 = threading.Thread(target=_insert_return, args=(uuid.uuid4(),))
        r1.start()
        r2.start()
        r1.join(timeout=10)
        r2.join(timeout=10)
        assert sorted(ret_results) == ["ok", "unique_violation"]
    finally:
        with _admin_conn() as cleanup_conn:
            with cleanup_conn.transaction():
                cleanup_conn.execute("delete from public.payments where customer_id = %s", (cust,))
                cleanup_conn.execute("delete from public.returns where customer_id = %s", (cust,))
                cleanup_conn.execute("delete from public.orders where customer_id = %s", (cust,))
                cleanup_conn.execute("delete from auth.users where id = %s", (cust,))


def test_rls_customer_only_visibility_and_write_denial():
    with _admin_conn() as conn:
        with conn.transaction(force_rollback=True):
            cur = conn.cursor()
            cust_a = _create_user(cur)
            cust_b = _create_user(cur)
            order_a = _create_order(cur, cust_a)
            order_b = _create_order(cur, cust_b)

            pay_a = cur.execute(
                "insert into public.payments "
                "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                "values (%s, %s, 199.90, 'INR', 'succeeded', %s, %s) returning id",
                (order_a, cust_a, uuid.uuid4(), FP_VALID),
            ).fetchone()[0]
            pay_b = cur.execute(
                "insert into public.payments "
                "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                "values (%s, %s, 199.90, 'INR', 'succeeded', %s, %s) returning id",
                (order_b, cust_b, uuid.uuid4(), FP_VALID),
            ).fetchone()[0]
            ret_a = cur.execute(
                "insert into public.returns "
                "(order_id, customer_id, reason, client_request_id, request_fingerprint) "
                "values (%s, %s, 'Own return', %s, %s) returning id",
                (order_a, cust_a, uuid.uuid4(), FP_VALID),
            ).fetchone()[0]
            cur.execute(
                "insert into public.returns "
                "(order_id, customer_id, reason, client_request_id, request_fingerprint) "
                "values (%s, %s, 'Foreign return', %s, %s)",
                (order_b, cust_b, uuid.uuid4(), FP_VALID),
            )

            # Direct anon and authenticated access (SELECT/INSERT/UPDATE/DELETE) is denied.
            for role in ("anon", "authenticated"):
                for sql in (
                    "select id from public.payments",
                    "select id from public.returns",
                    f"insert into public.payments (order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                    f"values ('{order_a}', '{cust_a}', 199.90, 'INR', 'pending', '{uuid.uuid4()}', '\\x{'aa'*32}')",
                    f"insert into public.returns (order_id, customer_id, reason, client_request_id, request_fingerprint) "
                    f"values ('{order_a}', '{cust_a}', 'Probe', '{uuid.uuid4()}', '\\x{'aa'*32}')",
                    "update public.payments set status = 'failed'",
                    "delete from public.payments",
                    "update public.returns set status = 'approved'",
                    "delete from public.returns",
                ):
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        with conn.transaction():
                            cur.execute(f"set local role {role}")
                            if role == "authenticated":
                                cur.execute(
                                    "select set_config('request.jwt.claims', %s, true)",
                                    (json.dumps({"sub": str(cust_a), "role": "authenticated"}),),
                                )
                            cur.execute(sql)

            # Temporary SELECT grant to authenticated proves RLS filters to own rows only.
            cur.execute("grant select on public.payments, public.returns to authenticated")
            cur.execute("set local role authenticated")
            cur.execute(
                "select set_config('request.jwt.claims', %s, true)",
                (json.dumps({"sub": str(cust_a), "role": "authenticated"}),),
            )
            assert [r[0] for r in cur.execute("select id from public.payments").fetchall()] == [pay_a]
            assert [r[0] for r in cur.execute("select id from public.returns").fetchall()] == [ret_a]
            assert cur.execute("select id from public.payments where id = %s", (pay_b,)).fetchall() == []

    # shoppilot_api can SELECT and INSERT payments/returns, rejects cross-customer FK,
    # and cannot UPDATE/DELETE payments, returns, or orders.
    with _admin_conn() as setup_conn:
        with setup_conn.transaction():
            cust_api_a = _create_user(setup_conn.cursor())
            cust_api_b = _create_user(setup_conn.cursor())
            order_api_a = _create_order(setup_conn.cursor(), cust_api_a, status="delivered", total="250.00")
    try:
        with _api_conn() as api_conn:
            with api_conn.transaction():
                api_pay_id = api_conn.execute(
                    "insert into public.payments "
                    "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                    "values (%s, %s, 250.00, 'INR', 'pending', %s, %s) returning id",
                    (order_api_a, cust_api_a, uuid.uuid4(), FP_VALID),
                ).fetchone()[0]
                api_ret_id = api_conn.execute(
                    "insert into public.returns "
                    "(order_id, customer_id, reason, client_request_id, request_fingerprint) "
                    "values (%s, %s, 'API role probe', %s, %s) returning id",
                    (order_api_a, cust_api_a, uuid.uuid4(), FP_VALID),
                ).fetchone()[0]
                assert api_conn.execute(
                    "select id from public.payments where id = %s", (api_pay_id,)
                ).fetchone() == (api_pay_id,)
                assert api_conn.execute(
                    "select id from public.returns where id = %s", (api_ret_id,)
                ).fetchone() == (api_ret_id,)

            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with api_conn.transaction():
                    api_conn.execute(
                        "insert into public.payments "
                        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
                        "values (%s, %s, 250.00, 'INR', 'pending', %s, %s)",
                        (order_api_a, cust_api_b, uuid.uuid4(), FP_VALID),
                    )

            for sql in (
                "update public.payments set status = 'failed'",
                "delete from public.payments",
                "update public.returns set status = 'approved'",
                "delete from public.returns",
                "update public.orders set status = 'cancelled'",
                "select count(*) from shoppilot_ticket.refund_decisions",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with api_conn.transaction():
                        api_conn.execute(sql)
    finally:
        with _admin_conn() as cleanup_conn:
            with cleanup_conn.transaction():
                cleanup_conn.execute("delete from public.payments where order_id = %s", (order_api_a,))
                cleanup_conn.execute("delete from public.returns where order_id = %s", (order_api_a,))
                cleanup_conn.execute("delete from public.orders where id = %s", (order_api_a,))
                cleanup_conn.execute("delete from auth.users where id in (%s, %s)", (cust_api_a, cust_api_b))


def test_refund_settlement_and_dual_currency_policy_integrity():
    with _admin_conn() as conn:
        with conn.transaction(force_rollback=True):
            cur = conn.cursor()
            cust = _create_user(cur)
            now = datetime.now(timezone.utc)

            # INR policy <= 500.00 inclusive succeeds; > 500.00 fails.
            inr_policy = cur.execute(
                "insert into shoppilot_ticket.return_policies "
                "(origin, version, currency, effective_from, effective_until, timezone_name, "
                "window_days, eligible_status, scope, exclude_final_sale, require_condition, "
                "require_packaging, include_tax, include_shipping, auto_approval_limit, "
                "approval_ref, approval_digest) values "
                "('synthetic', 1, 'INR', %s, %s, 'Asia/Kolkata', 30, 'delivered', 'whole_order', "
                "true, false, false, true, false, 500.00, 'PD-04 INR 500', %s) returning id",
                (now - timedelta(days=1), now + timedelta(days=30), FP_VALID),
            ).fetchone()[0]

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into shoppilot_ticket.return_policies "
                        "(origin, version, currency, effective_from, effective_until, timezone_name, "
                        "window_days, eligible_status, scope, exclude_final_sale, require_condition, "
                        "require_packaging, include_tax, include_shipping, auto_approval_limit, "
                        "approval_ref, approval_digest) values "
                        "('synthetic', 2, 'INR', %s, %s, 'Asia/Kolkata', 30, 'delivered', 'whole_order', "
                        "true, false, false, true, false, 500.01, 'Too high', %s)",
                        (now - timedelta(days=1), now + timedelta(days=30), FP_VALID),
                    )

            usd_policy = cur.execute(
                "insert into shoppilot_ticket.return_policies "
                "(origin, version, currency, effective_from, effective_until, timezone_name, "
                "window_days, eligible_status, scope, exclude_final_sale, require_condition, "
                "require_packaging, include_tax, include_shipping, auto_approval_limit, "
                "approval_ref, approval_digest) values "
                "('synthetic', 1, 'USD', %s, %s, 'UTC', 30, 'delivered', 'whole_order', "
                "true, false, false, true, false, 50.00, 'USD 50', %s) returning id",
                (now - timedelta(days=1), now + timedelta(days=30), FP_VALID),
            ).fetchone()[0]

            inr_order = _create_order(cur, cust, status="delivered", total="450.00", currency="INR")
            ticket = _create_ticket(cur, cust, inr_order)
            job = cur.execute(
                "insert into shoppilot_ticket.jobs (ticket_id, generation, source, status) "
                "values (%s, 1, 'created', 'queued') returning id",
                (ticket,),
            ).fetchone()[0]
            msg = cur.execute(
                "insert into public.ticket_messages (ticket_id, sender_type, sender_id, content) "
                "values (%s, 'customer', %s, 'confirm') returning id",
                (ticket, cust),
            ).fetchone()[0]
            cur.execute(
                "insert into shoppilot_ticket.order_facts "
                "(order_id, revision, origin, source_ref, policy_id, purchased_at, currency) "
                "values (%s, 1, 'synthetic', 't23-1-inr', %s, %s, 'INR')",
                (inr_order, inr_policy, now - timedelta(days=2)),
            )

            # Valid INR refund decision with settled state.
            cur.execute(
                "insert into shoppilot_ticket.refund_decisions "
                "(ticket_id, job_id, order_id, facts_revision, policy_id, confirmation_message_id, "
                "currency, calculated_amount, disposition, reason, reserved_amount, settlement, "
                "settled_at, settlement_ref) "
                "values (%s, %s, %s, 1, %s, %s, 'INR', 450.00, 'internally_approved', 'within_limit', "
                "450.00, 'settled', %s, 'sim-ref-001')",
                (ticket, job, inr_order, inr_policy, msg, now),
            )

            # Cross-currency refund_decision (USD policy on INR order) rejected.
            ticket2 = _create_ticket(cur, cust, inr_order)
            msg2 = cur.execute(
                "insert into public.ticket_messages (ticket_id, sender_type, sender_id, content) "
                "values (%s, 'customer', %s, 'confirm') returning id",
                (ticket2, cust),
            ).fetchone()[0]
            job2 = cur.execute(
                "insert into shoppilot_ticket.jobs (ticket_id, generation, source, status) "
                "values (%s, 1, 'created', 'queued') returning id",
                (ticket2,),
            ).fetchone()[0]
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into shoppilot_ticket.refund_decisions "
                        "(ticket_id, job_id, order_id, facts_revision, policy_id, confirmation_message_id, "
                        "currency, calculated_amount, disposition, reason, reserved_amount, settlement) "
                        "values (%s, %s, %s, 1, %s, %s, 'USD', 45.00, 'pending_review', 'above_limit', "
                        "0, 'not_settled')",
                        (ticket2, job2, inr_order, usd_policy, msg2),
                    )

            # Invalid settlement state rejected.
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into shoppilot_ticket.refund_decisions "
                        "(ticket_id, job_id, order_id, facts_revision, policy_id, confirmation_message_id, "
                        "currency, calculated_amount, disposition, reason, reserved_amount, settlement) "
                        "values (%s, %s, %s, 1, %s, %s, 'INR', 450.00, 'pending_review', 'above_limit', "
                        "0, 'bogus')",
                        (ticket2, job2, inr_order, inr_policy, msg2),
                    )

            # Settled without settled_at/settlement_ref rejected.
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    cur.execute(
                        "insert into shoppilot_ticket.refund_decisions "
                        "(ticket_id, job_id, order_id, facts_revision, policy_id, confirmation_message_id, "
                        "currency, calculated_amount, disposition, reason, reserved_amount, settlement) "
                        "values (%s, %s, %s, 1, %s, %s, 'INR', 450.00, 'internally_approved', 'within_limit', "
                        "450.00, 'settled')",
                        (ticket2, job2, inr_order, inr_policy, msg2),
                    )


def test_historical_seeded_data_preserved():
    with _admin_conn() as conn:
        usd_orders = conn.execute(
            "select count(*), coalesce(sum(total), 0) from public.orders where currency = 'USD'"
        ).fetchone()
        assert usd_orders[0] >= 12
        assert usd_orders[1] > 0

        # Non-pending historical orders must never be expired or stock-restored;
        # pending seeded orders may have backfilled expires_at (created_at + 30m)
        # without fabricating stock restoration.
        touched_non_pending = conn.execute(
            "select count(*) from public.orders "
            "where status <> 'pending' and (expires_at is not null or stock_restored_at is not null)"
        ).fetchone()[0]
        assert touched_non_pending == 0

        invalid_pending = conn.execute(
            "select count(*) from public.orders "
            "where status = 'pending' and ("
            "  stock_restored_at is not null "
            "  or (expires_at is not null and expires_at <> created_at + interval '30 minutes')"
            ")"
        ).fetchone()[0]
        assert invalid_pending == 0

        inr_products = conn.execute(
            "select count(*) from public.products where currency = 'INR' and stock >= 0"
        ).fetchone()[0]
        assert inr_products >= 20
