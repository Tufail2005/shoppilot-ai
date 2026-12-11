"""Phase 23 (T-23.2) PostgreSQL tests for order status transition enforcement."""

from __future__ import annotations

import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import psycopg
import pytest

ADMIN_DATABASE_URL = os.environ["ADMIN_DATABASE_URL"]
DATABASE_URL = os.environ["DATABASE_URL"]

FP_VALID = b"\xbb" * 32

ALL_ORDER_STATUSES = (
    "pending",
    "confirmed",
    "processing",
    "shipped",
    "delivered",
    "cancelled",
    "refunded",
)

ALLOWED_TRANSITIONS = {
    ("pending", "confirmed"),
    ("pending", "cancelled"),
    ("confirmed", "processing"),
    ("confirmed", "cancelled"),
    ("confirmed", "refunded"),
    ("processing", "shipped"),
    ("shipped", "delivered"),
    ("delivered", "refunded"),
    ("cancelled", "refunded"),
}


def _admin_conn():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5)


def _api_conn():
    return psycopg.connect(DATABASE_URL, connect_timeout=5)


def _create_user(cur, role: str = "customer", *, banned: bool = False, deleted: bool = False) -> uuid.UUID:
    uid = uuid.uuid4()
    cur.execute(
        "insert into auth.users (id, email, raw_user_meta_data, banned_until, deleted_at) "
        "values (%s, %s, '{}'::jsonb, %s, %s)",
        (
            uid,
            f"t23_2_{uid}@example.com",
            datetime.now(timezone.utc) + timedelta(days=1) if banned else None,
            datetime.now(timezone.utc) if deleted else None,
        ),
    )
    if role != "customer":
        cur.execute("update public.profiles set role = %s where id = %s", (role, uid))
    return uid


def _create_product(cur, *, stock: int = 10, price: str = "199.90", currency: str = "INR") -> uuid.UUID:
    sku = f"T232-{uuid.uuid4().hex[:10]}"
    return cur.execute(
        "insert into public.products (sku, name, price, stock, currency) "
        "values (%s, %s, %s, %s, %s) returning id",
        (sku, f"Product {sku}", price, stock, currency),
    ).fetchone()[0]


def _create_order(
    cur,
    customer_id: uuid.UUID,
    *,
    status: str = "pending",
    total: str = "199.90",
    currency: str = "INR",
    expires_at: datetime | None = None,
    stock_restored_at: datetime | None = None,
) -> uuid.UUID:
    return cur.execute(
        "insert into public.orders (customer_id, status, total, currency, expires_at, stock_restored_at) "
        "values (%s, %s, %s, %s, %s, %s) returning id",
        (customer_id, status, total, currency, expires_at, stock_restored_at),
    ).fetchone()[0]


def _add_order_item(cur, order_id: uuid.UUID, product_id: uuid.UUID, quantity: int, price: str = "199.90") -> None:
    cur.execute(
        "insert into public.order_items (order_id, product_id, quantity, price) "
        "values (%s, %s, %s, %s)",
        (order_id, product_id, quantity, price),
    )


def _create_payment(
    cur,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
    *,
    amount: str = "199.90",
    currency: str = "INR",
    status: str = "succeeded",
) -> uuid.UUID:
    return cur.execute(
        "insert into public.payments "
        "(order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint) "
        "values (%s, %s, %s, %s, %s, %s, %s) returning id",
        (order_id, customer_id, amount, currency, status, uuid.uuid4(), FP_VALID),
    ).fetchone()[0]


def _create_refund_decision(
    cur,
    *,
    order_id: uuid.UUID,
    customer_id: uuid.UUID,
    currency: str = "INR",
    calculated_amount: str = "199.90",
    reserved_amount: str = "199.90",
    disposition: str = "internally_approved",
    reason: str = "within_limit",
    settlement: str = "settled",
    settled_at: datetime | None = None,
    settlement_ref: str | None = "sim-settle-001",
) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    if settlement == "settled" and settled_at is None:
        settled_at = now
    policy_id = cur.execute(
        "insert into shoppilot_ticket.return_policies "
        "(origin, version, currency, effective_from, effective_until, timezone_name, "
        "window_days, eligible_status, scope, exclude_final_sale, require_condition, "
        "require_packaging, include_tax, include_shipping, auto_approval_limit, "
        "approval_ref, approval_digest) values "
        "('synthetic', %s, %s, %s, %s, 'UTC', 30, 'delivered', 'whole_order', "
        "true, false, false, true, false, %s, %s, %s) returning id",
        (
            int(uuid.uuid4().int % 1_000_000_000),
            currency,
            now - timedelta(days=1),
            now + timedelta(days=30),
            "500.00" if currency == "INR" else "50.00",
            f"T23.2 {currency}",
            FP_VALID,
        ),
    ).fetchone()[0]
    ticket_id = cur.execute(
        "insert into public.tickets (customer_id, order_id, subject) "
        "values (%s, %s, 'T-23.2 refund') returning id",
        (customer_id, order_id),
    ).fetchone()[0]
    job_id = cur.execute(
        "insert into shoppilot_ticket.jobs (ticket_id, generation, source, status) "
        "values (%s, 1, 'created', 'queued') returning id",
        (ticket_id,),
    ).fetchone()[0]
    msg_id = cur.execute(
        "insert into public.ticket_messages (ticket_id, sender_type, sender_id, content) "
        "values (%s, 'customer', %s, 'confirm') returning id",
        (ticket_id, customer_id),
    ).fetchone()[0]
    facts_revision = cur.execute(
        "select coalesce(max(revision), 0) + 1 from shoppilot_ticket.order_facts where order_id = %s",
        (order_id,),
    ).fetchone()[0]
    cur.execute(
        "insert into shoppilot_ticket.order_facts "
        "(order_id, revision, origin, source_ref, policy_id, purchased_at, currency) "
        "values (%s, %s, 'synthetic', %s, %s, %s, %s)",
        (order_id, facts_revision, f"t23-2-{uuid.uuid4()}", policy_id, now - timedelta(days=1), currency),
    )
    return cur.execute(
        "insert into shoppilot_ticket.refund_decisions "
        "(ticket_id, job_id, order_id, facts_revision, policy_id, confirmation_message_id, "
        "currency, calculated_amount, disposition, reason, reserved_amount, settlement, "
        "settled_at, settlement_ref) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
        (
            ticket_id,
            job_id,
            order_id,
            facts_revision,
            policy_id,
            msg_id,
            currency,
            calculated_amount,
            disposition,
            reason,
            reserved_amount,
            settlement,
            settled_at,
            settlement_ref,
        ),
    ).fetchone()[0]


def test_pd01_full_order_status_transition_matrix():
    with _admin_conn() as conn:
        with conn.transaction(force_rollback=True):
            cur = conn.cursor()
            cust = _create_user(cur)

            for src in ALL_ORDER_STATUSES:
                for dst in ALL_ORDER_STATUSES:
                    order_id = _create_order(cur, cust, status=src)
                    if src == dst or (src, dst) in ALLOWED_TRANSITIONS:
                        updated = cur.execute(
                            "update public.orders set status = %s where id = %s returning status::text",
                            (dst, order_id),
                        ).fetchone()[0]
                        assert updated == dst
                    else:
                        with pytest.raises(psycopg.errors.CheckViolation) as exc_info:
                            with conn.transaction():
                                cur.execute(
                                    "update public.orders set status = %s where id = %s",
                                    (dst, order_id),
                                )
                        assert exc_info.value.diag.constraint_name == "orders_status_transition"


def test_direct_update_denied_and_function_permissions_and_search_path():
    scoped_fns = (
        "confirm_order_payment",
        "cancel_order_with_restoration",
        "admin_advance_order_status",
        "mark_order_refunded",
    )

    with _admin_conn() as conn:
        # SECURITY DEFINER + search_path = ''
        rows = conn.execute(
            "select p.proname, p.prosecdef, p.proconfig "
            "from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
            "where n.nspname = 'public' and p.proname = any(%s)",
            (list(scoped_fns),),
        ).fetchall()
        assert len(rows) == 4
        for name, prosecdef, proconfig in rows:
            assert prosecdef is True, f"{name} must be SECURITY DEFINER"
            assert proconfig is not None and any(
                item.startswith("search_path=") for item in proconfig
            ), f"{name} must set search_path = ''"
            assert 'search_path=""' in proconfig, f"{name} must set empty search_path: {proconfig}"

        # Trigger function is private and not executable by PUBLIC/shoppilot_api.
        trig_oid = conn.execute(
            "select 'private.enforce_order_status_transition()'::regprocedure::oid"
        ).fetchone()[0]
        for role in ("PUBLIC", "anon", "authenticated", "shoppilot_api"):
            if role == "PUBLIC":
                has_priv = conn.execute(
                    "select exists ("
                    "  select 1 from pg_proc p "
                    "  cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
                    "  where p.oid = %s and a.grantee = 0 and a.privilege_type = 'EXECUTE'"
                    ")",
                    (trig_oid,),
                ).fetchone()[0]
            else:
                has_priv = conn.execute(
                    "select has_function_privilege(%s, %s, 'EXECUTE')",
                    (role, trig_oid),
                ).fetchone()[0]
            assert has_priv is False, f"{role} must not execute trigger function"

        # Scoped functions: PUBLIC/anon/authenticated denied; shoppilot_api granted.
        for fn in scoped_fns:
            fn_oid = conn.execute(
                "select p.oid from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
                "where n.nspname = 'public' and p.proname = %s",
                (fn,),
            ).fetchone()[0]
            pub_exec = conn.execute(
                "select exists ("
                "  select 1 from pg_proc p "
                "  cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a "
                "  where p.oid = %s and a.grantee = 0 and a.privilege_type = 'EXECUTE'"
                ")",
                (fn_oid,),
            ).fetchone()[0]
            assert pub_exec is False, f"PUBLIC must not execute {fn}"
            for role in ("anon", "authenticated"):
                assert conn.execute(
                    "select has_function_privilege(%s, %s, 'EXECUTE')",
                    (role, fn_oid),
                ).fetchone()[0] is False, f"{role} must not execute {fn}"
            assert conn.execute(
                "select has_function_privilege('shoppilot_api', %s, 'EXECUTE')",
                (fn_oid,),
            ).fetchone()[0] is True, f"shoppilot_api must execute {fn}"

        # Real execution denial for anon / authenticated.
        with conn.transaction(force_rollback=True):
            for role in ("anon", "authenticated"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with conn.transaction():
                        conn.execute(f"set local role {role}")
                        conn.execute(
                            "select * from public.confirm_order_payment(%s, %s, %s)",
                            (uuid.uuid4(), uuid.uuid4(), uuid.uuid4()),
                        )

    # Real shoppilot_api connection: direct UPDATE on orders/payments/returns denied,
    # while scoped functions are executable (failing on internal actor check, not ACL).
    with _api_conn() as api_conn:
        for sql in (
            "update public.orders set status = 'confirmed'",
            "update public.payments set status = 'succeeded'",
            "update public.returns set status = 'approved'",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with api_conn.transaction():
                    api_conn.execute(sql)

        for sql, params in (
            ("select * from public.admin_advance_order_status(%s, %s, 'processing')", (uuid.uuid4(), uuid.uuid4())),
            ("select * from public.mark_order_refunded(%s, %s, %s)", (uuid.uuid4(), uuid.uuid4(), uuid.uuid4())),
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege) as exc_info:
                with api_conn.transaction():
                    api_conn.execute(sql, params)
            assert "Insufficient permissions" in str(exc_info.value)


def test_confirm_order_payment_integrity_and_permissions():
    with _admin_conn() as admin_conn:
        with admin_conn.transaction():
            cur = admin_conn.cursor()
            cust_a = _create_user(cur, role="customer")
            cust_b = _create_user(cur, role="customer")
            admin_u = _create_user(cur, role="admin")
            banned_u = _create_user(cur, role="customer", banned=True)

            o_valid = _create_order(
                cur, cust_a, status="pending", total="250.00", currency="INR",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=25),
            )
            p_valid = _create_payment(cur, o_valid, cust_a, amount="250.00", currency="INR", status="succeeded")

            o_mismatch_amt = _create_order(cur, cust_a, status="pending", total="300.00", currency="INR")
            p_mismatch_amt = _create_payment(cur, o_mismatch_amt, cust_a, amount="250.00", currency="INR", status="succeeded")

            o_pending_pay = _create_order(cur, cust_a, status="pending", total="150.00", currency="INR")
            p_pending_pay = _create_payment(cur, o_pending_pay, cust_a, amount="150.00", currency="INR", status="pending")

            o_failed_pay = _create_order(cur, cust_a, status="pending", total="150.00", currency="INR")
            p_failed_pay = _create_payment(cur, o_failed_pay, cust_a, amount="150.00", currency="INR", status="failed")

            o_expired = _create_order(
                cur, cust_a, status="pending", total="150.00", currency="INR",
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
            )
            p_expired = _create_payment(cur, o_expired, cust_a, amount="150.00", currency="INR", status="succeeded")

            o_other = _create_order(cur, cust_b, status="pending", total="100.00", currency="INR")
            p_other = _create_payment(cur, o_other, cust_b, amount="100.00", currency="INR", status="succeeded")

            o_banned = _create_order(cur, banned_u, status="pending", total="100.00", currency="INR")
            p_banned = _create_payment(cur, o_banned, banned_u, amount="100.00", currency="INR", status="succeeded")

        try:
            with _api_conn() as api_conn:
                # Foreign customer rejected
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.confirm_order_payment(%s, %s, %s)",
                            (cust_b, o_valid, p_valid),
                        )

                # Admin role rejected (customer-only operation)
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.confirm_order_payment(%s, %s, %s)",
                            (admin_u, o_valid, p_valid),
                        )

                # Banned customer rejected
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.confirm_order_payment(%s, %s, %s)",
                            (banned_u, o_banned, p_banned),
                        )

                # Amount mismatch rejected
                with pytest.raises(psycopg.errors.CheckViolation):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.confirm_order_payment(%s, %s, %s)",
                            (cust_a, o_mismatch_amt, p_mismatch_amt),
                        )

                # Pending / failed payment rejected
                for oid, pid in ((o_pending_pay, p_pending_pay), (o_failed_pay, p_failed_pay)):
                    with pytest.raises(psycopg.errors.CheckViolation):
                        with api_conn.transaction():
                            api_conn.execute(
                                "select * from public.confirm_order_payment(%s, %s, %s)",
                                (cust_a, oid, pid),
                            )

                # Payment belonging to another order rejected
                with pytest.raises(psycopg.errors.CheckViolation):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.confirm_order_payment(%s, %s, %s)",
                            (cust_a, o_valid, p_mismatch_amt),
                        )

                # Expired order rejected
                with pytest.raises(psycopg.errors.CheckViolation):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.confirm_order_payment(%s, %s, %s)",
                            (cust_a, o_expired, p_expired),
                        )

                # Valid confirmation succeeds
                with api_conn.transaction():
                    row = api_conn.execute(
                        "select status::text from public.confirm_order_payment(%s, %s, %s)",
                        (cust_a, o_valid, p_valid),
                    ).fetchone()
                    assert row == ("confirmed",)

                # Duplicate confirmation rejected with no duplicate audit entry
                with pytest.raises(psycopg.errors.CheckViolation):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.confirm_order_payment(%s, %s, %s)",
                            (cust_a, o_valid, p_valid),
                        )

            with _admin_conn() as verify_conn:
                audit_count = verify_conn.execute(
                    "select count(*) from public.audit_logs "
                    "where action = 'order.payment_confirmed' and metadata->>'order_id' = %s",
                    (str(o_valid),),
                ).fetchone()[0]
                assert audit_count == 1
        finally:
            with _admin_conn() as cleanup:
                with cleanup.transaction():
                    order_ids = [o_valid, o_mismatch_amt, o_pending_pay, o_failed_pay, o_expired, o_other, o_banned]
                    cleanup.execute("delete from public.audit_logs where metadata->>'order_id' = any(%s)", ([str(x) for x in order_ids],))
                    cleanup.execute("delete from public.payments where order_id = any(%s)", (order_ids,))
                    cleanup.execute("delete from public.orders where id = any(%s)", (order_ids,))
                    cleanup.execute("delete from auth.users where id in (%s, %s, %s, %s)", (cust_a, cust_b, admin_u, banned_u))


def test_cancel_order_with_restoration_eligibility_and_exactly_once():
    with _admin_conn() as admin_conn:
        with admin_conn.transaction():
            cur = admin_conn.cursor()
            cust_a = _create_user(cur, role="customer")
            cust_b = _create_user(cur, role="customer")
            admin_u = _create_user(cur, role="admin")

            prod_1 = _create_product(cur, stock=5, price="100.00")
            prod_2 = _create_product(cur, stock=8, price="50.00")

            # Unpaid pending order
            o_pending = _create_order(cur, cust_a, status="pending", total="250.00")
            _add_order_item(cur, o_pending, prod_1, 2, "100.00")
            _add_order_item(cur, o_pending, prod_2, 1, "50.00")
            cur.execute(
                "insert into public.audit_logs (actor_id, actor_type, action, resource, metadata) "
                "values (%s, 'customer', 'order.created', 'public.orders', jsonb_build_object('order_id', %s::text))",
                (cust_a, o_pending),
            )

            # Paid confirmed order
            o_confirmed = _create_order(cur, cust_a, status="confirmed", total="100.00")
            _add_order_item(cur, o_confirmed, prod_1, 1, "100.00")
            _create_payment(cur, o_confirmed, cust_a, amount="100.00", status="succeeded")
            cur.execute(
                "insert into public.audit_logs (actor_id, actor_type, action, resource, metadata) "
                "values (%s, 'customer', 'order.created', 'public.orders', jsonb_build_object('order_id', %s::text))",
                (cust_a, o_confirmed),
            )

            # Ineligible statuses
            o_processing = _create_order(cur, cust_a, status="processing", total="100.00")
            o_shipped = _create_order(cur, cust_a, status="shipped", total="100.00")
            o_delivered = _create_order(cur, cust_a, status="delivered", total="100.00")
            o_refunded = _create_order(cur, cust_a, status="refunded", total="100.00")

        try:
            with _api_conn() as api_conn:
                # Foreign customer rejected
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.cancel_order_with_restoration(%s, %s, %s)",
                            (cust_b, o_pending, "not mine"),
                        )

                # Ineligible statuses rejected
                for oid in (o_processing, o_shipped, o_delivered, o_refunded):
                    with pytest.raises(psycopg.errors.CheckViolation):
                        with api_conn.transaction():
                            api_conn.execute(
                                "select * from public.cancel_order_with_restoration(%s, %s, %s)",
                                (cust_a, oid, "too late"),
                            )

                # Rollback on failure inside same transaction restores nothing
                with pytest.raises(RuntimeError):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.cancel_order_with_restoration(%s, %s, %s)",
                            (cust_a, o_pending, "rollback probe"),
                        )
                        raise RuntimeError("force rollback")

                assert api_conn.execute(
                    "select stock from public.products where id = %s", (prod_1,)
                ).fetchone()[0] == 5

                # Valid unpaid cancellation restores stock once and sets stock_restored_at
                with api_conn.transaction():
                    status_out, restored_at = api_conn.execute(
                        "select status::text, stock_restored_at from public.cancel_order_with_restoration(%s, %s, %s)",
                        (cust_a, o_pending, "changed mind"),
                    ).fetchone()
                    assert status_out == "cancelled"
                    assert restored_at is not None

                assert api_conn.execute("select stock from public.products where id = %s", (prod_1,)).fetchone()[0] == 7
                assert api_conn.execute("select stock from public.products where id = %s", (prod_2,)).fetchone()[0] == 9

                # Duplicate cancel rejected, stock unchanged
                with pytest.raises(psycopg.errors.CheckViolation):
                    with api_conn.transaction():
                        api_conn.execute(
                            "select * from public.cancel_order_with_restoration(%s, %s, %s)",
                            (cust_a, o_pending, "duplicate"),
                        )
                assert api_conn.execute("select stock from public.products where id = %s", (prod_1,)).fetchone()[0] == 7

                # Admin can cancel paid confirmed order: cancels & restores stock, does NOT mark refunded
                with api_conn.transaction():
                    status_out, restored_at = api_conn.execute(
                        "select status::text, stock_restored_at from public.cancel_order_with_restoration(%s, %s, %s)",
                        (admin_u, o_confirmed, "admin cancel"),
                    ).fetchone()
                    assert status_out == "cancelled"
                    assert restored_at is not None

                assert api_conn.execute("select stock from public.products where id = %s", (prod_1,)).fetchone()[0] == 8

            with _admin_conn() as verify_conn:
                # Paid cancellation did NOT fabricate refund_decisions
                rd_count = verify_conn.execute(
                    "select count(*) from shoppilot_ticket.refund_decisions where order_id = %s",
                    (o_confirmed,),
                ).fetchone()[0]
                assert rd_count == 0

                audit_meta = verify_conn.execute(
                    "select metadata from public.audit_logs "
                    "where action = 'order.cancelled' and metadata->>'order_id' = %s",
                    (str(o_confirmed),),
                ).fetchone()[0]
                assert audit_meta["requires_refund"] is True
                assert audit_meta["stock_restored"] is True
        finally:
            with _admin_conn() as cleanup:
                with cleanup.transaction():
                    order_ids = [o_pending, o_confirmed, o_processing, o_shipped, o_delivered, o_refunded]
                    cleanup.execute("delete from public.audit_logs where metadata->>'order_id' = any(%s)", ([str(x) for x in order_ids],))
                    cleanup.execute("delete from public.payments where order_id = any(%s)", (order_ids,))
                    cleanup.execute("delete from public.orders where id = any(%s)", (order_ids,))
                    cleanup.execute("delete from public.products where id in (%s, %s)", (prod_1, prod_2))
                    cleanup.execute("delete from auth.users where id in (%s, %s, %s)", (cust_a, cust_b, admin_u))


def test_concurrent_payment_confirmation_and_cancellation_serializes_cleanly():
    with _admin_conn() as admin_conn:
        with admin_conn.transaction():
            cur = admin_conn.cursor()
            cust = _create_user(cur, role="customer")
            prod = _create_product(cur, stock=10, price="200.00")
            order_id = _create_order(
                cur, cust, status="pending", total="200.00",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=20),
            )
            _add_order_item(cur, order_id, prod, 3, "200.00")
            payment_id = _create_payment(cur, order_id, cust, amount="200.00", status="succeeded")
            cur.execute(
                "insert into public.audit_logs (actor_id, actor_type, action, resource, metadata) "
                "values (%s, 'customer', 'order.created', 'public.orders', jsonb_build_object('order_id', %s::text))",
                (cust, order_id),
            )

    try:
        barrier = threading.Barrier(2)
        results: dict[str, tuple[str, object]] = {}

        def _run_pay():
            with _api_conn() as c:
                barrier.wait(timeout=5)
                try:
                    with c.transaction():
                        res = c.execute(
                            "select status::text from public.confirm_order_payment(%s, %s, %s)",
                            (cust, order_id, payment_id),
                        ).fetchone()[0]
                    results["pay"] = ("ok", res)
                except Exception as exc:  # noqa: BLE001
                    results["pay"] = ("err", type(exc))

        def _run_cancel():
            with _api_conn() as c:
                barrier.wait(timeout=5)
                try:
                    with c.transaction():
                        res = c.execute(
                            "select status::text from public.cancel_order_with_restoration(%s, %s, %s)",
                            (cust, order_id, "race"),
                        ).fetchone()[0]
                    results["cancel"] = ("ok", res)
                except Exception as exc:  # noqa: BLE001
                    results["cancel"] = ("err", type(exc))

        t1 = threading.Thread(target=_run_pay)
        t2 = threading.Thread(target=_run_cancel)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        outcomes = sorted([results["pay"][0], results["cancel"][0]])
        assert results["cancel"] == ("ok", "cancelled"), f"Cancel must succeed from pending or confirmed: {results}"
        assert outcomes in (["err", "ok"], ["ok", "ok"]), f"Unexpected race outcome: {results}"

        with _admin_conn() as verify_conn:
            final_status, restored_at = verify_conn.execute(
                "select status::text, stock_restored_at from public.orders where id = %s",
                (order_id,),
            ).fetchone()
            stock_after = verify_conn.execute(
                "select stock from public.products where id = %s", (prod,)
            ).fetchone()[0]
            assert final_status == "cancelled"
            assert restored_at is not None
            assert stock_after == 13
    finally:
        with _admin_conn() as cleanup:
            with cleanup.transaction():
                cleanup.execute("delete from public.audit_logs where metadata->>'order_id' = %s", (str(order_id),))
                cleanup.execute("delete from public.payments where order_id = %s", (order_id,))
                cleanup.execute("delete from public.orders where id = %s", (order_id,))
                cleanup.execute("delete from public.products where id = %s", (prod,))
                cleanup.execute("delete from auth.users where id = %s", (cust,))


def test_concurrent_duplicate_cancellations_restore_stock_once():
    with _admin_conn() as admin_conn:
        with admin_conn.transaction():
            cur = admin_conn.cursor()
            cust = _create_user(cur, role="customer")
            prod = _create_product(cur, stock=10, price="200.00")
            order_id = _create_order(cur, cust, status="pending", total="200.00")
            _add_order_item(cur, order_id, prod, 4, "200.00")
            cur.execute(
                "insert into public.audit_logs (actor_id, actor_type, action, resource, metadata) "
                "values (%s, 'customer', 'order.created', 'public.orders', jsonb_build_object('order_id', %s::text))",
                (cust, order_id),
            )

    try:
        barrier = threading.Barrier(2)
        results: list[tuple[str, object]] = []
        lock = threading.Lock()

        def _run_cancel():
            with _api_conn() as c:
                barrier.wait(timeout=5)
                try:
                    with c.transaction():
                        res = c.execute(
                            "select status::text from public.cancel_order_with_restoration(%s, %s, %s)",
                            (cust, order_id, "double cancel"),
                        ).fetchone()[0]
                    with lock:
                        results.append(("ok", res))
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        results.append(("err", type(exc)))

        t1 = threading.Thread(target=_run_cancel)
        t2 = threading.Thread(target=_run_cancel)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        assert sorted(r[0] for r in results) == ["err", "ok"], f"Expected 1 winner, 1 loser: {results}"
        with _admin_conn() as verify_conn:
            assert verify_conn.execute(
                "select stock from public.products where id = %s", (prod,)
            ).fetchone()[0] == 14
    finally:
        with _admin_conn() as cleanup:
            with cleanup.transaction():
                cleanup.execute("delete from public.audit_logs where metadata->>'order_id' = %s", (str(order_id),))
                cleanup.execute("delete from public.orders where id = %s", (order_id,))
                cleanup.execute("delete from public.products where id = %s", (prod,))
                cleanup.execute("delete from auth.users where id = %s", (cust,))


def test_admin_advance_order_status_and_mark_order_refunded():
    with _admin_conn() as conn:
        with conn.transaction(force_rollback=True):
            cur = conn.cursor()
            cust = _create_user(cur, role="customer")
            admin_u = _create_user(cur, role="admin")

            o_flow = _create_order(cur, cust, status="confirmed", total="300.00", currency="INR")
            o_pending = _create_order(cur, cust, status="pending", total="100.00", currency="INR")

            # Refund tests
            o_delivered = _create_order(cur, cust, status="delivered", total="300.00", currency="INR")
            _create_payment(cur, o_delivered, cust, amount="300.00", currency="INR", status="succeeded")
            rd_unsettled = _create_refund_decision(
                cur, order_id=o_delivered, customer_id=cust, currency="INR",
                calculated_amount="300.00", reserved_amount="300.00",
                settlement="not_settled", settlement_ref=None,
            )

            o_delivered_partial = _create_order(cur, cust, status="delivered", total="300.00", currency="INR")
            _create_payment(cur, o_delivered_partial, cust, amount="300.00", currency="INR", status="succeeded")
            rd_partial = _create_refund_decision(
                cur, order_id=o_delivered_partial, customer_id=cust, currency="INR",
                calculated_amount="100.00", reserved_amount="100.00",
                settlement="settled", settlement_ref="partial-ref-1",
            )

            o_delivered_full = _create_order(cur, cust, status="delivered", total="300.00", currency="INR")
            _create_payment(cur, o_delivered_full, cust, amount="300.00", currency="INR", status="succeeded")
            rd_full = _create_refund_decision(
                cur, order_id=o_delivered_full, customer_id=cust, currency="INR",
                calculated_amount="300.00", reserved_amount="300.00",
                settlement="settled", settlement_ref="full-ref-1",
            )

            o_usd = _create_order(cur, cust, status="delivered", total="25.00", currency="USD")
            rd_usd = _create_refund_decision(
                cur, order_id=o_usd, customer_id=cust, currency="USD",
                calculated_amount="25.00", reserved_amount="25.00",
                settlement="settled", settlement_ref="usd-ref-1",
            )

            # Customer denied admin fulfilment
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute(
                        "select * from public.admin_advance_order_status(%s, %s, 'processing')",
                        (cust, o_flow),
                    )

            # Invalid jumps rejected
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "select * from public.admin_advance_order_status(%s, %s, 'processing')",
                        (admin_u, o_pending),
                    )
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "select * from public.admin_advance_order_status(%s, %s, 'shipped')",
                        (admin_u, o_flow),
                    )

            # Valid sequence: confirmed -> processing -> shipped -> delivered
            for target in ("processing", "shipped", "delivered"):
                with conn.transaction():
                    got = conn.execute(
                        "select status::text from public.admin_advance_order_status(%s, %s, %s)",
                        (admin_u, o_flow, target),
                    ).fetchone()[0]
                    assert got == target

            # Customer denied mark_order_refunded
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                with conn.transaction():
                    conn.execute(
                        "select * from public.mark_order_refunded(%s, %s, %s)",
                        (cust, o_delivered_full, rd_full),
                    )

            # Approved but not_settled rejected
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "select * from public.mark_order_refunded(%s, %s, %s)",
                        (admin_u, o_delivered, rd_unsettled),
                    )

            # Settled partial refund cannot mark whole order refunded
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "select * from public.mark_order_refunded(%s, %s, %s)",
                        (admin_u, o_delivered_partial, rd_partial),
                    )

            # Wrong order / currency mismatch rejected
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "select * from public.mark_order_refunded(%s, %s, %s)",
                        (admin_u, o_delivered_full, rd_usd),
                    )

            # Valid settled whole-order refund transitions delivered -> refunded (both INR and historical USD)
            with conn.transaction():
                assert conn.execute(
                    "select status::text from public.mark_order_refunded(%s, %s, %s)",
                    (admin_u, o_delivered_full, rd_full),
                ).fetchone()[0] == "refunded"
                assert conn.execute(
                    "select status::text from public.mark_order_refunded(%s, %s, %s)",
                    (admin_u, o_usd, rd_usd),
                ).fetchone()[0] == "refunded"

            # Duplicate mark_order_refunded rejected
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "select * from public.mark_order_refunded(%s, %s, %s)",
                        (admin_u, o_delivered_full, rd_full),
                    )
