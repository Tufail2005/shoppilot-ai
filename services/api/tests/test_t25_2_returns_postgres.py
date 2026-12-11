"""PostgreSQL integration and concurrency tests for Phase 25 (T-25.2) return initiation."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import os
import threading
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from tests.conftest import LOCAL_SUPABASE_URL
from tests.test_admin_overview import db  # noqa: F401


def _admin_db_url() -> str:
    url = os.environ.get("TEST_ADMIN_DATABASE_URL")
    if not url:
        pytest.skip("TEST_ADMIN_DATABASE_URL not set; requires disposable Postgres stack")
    return url


@pytest.fixture()
def return_accounts(db):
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
                email = f"return-{name}-{uuid4()}@example.test"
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
                    delete from public.escalations
                    where ticket_id in (select id from public.tickets where customer_id = %s)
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
                db.execute(
                    """
                    delete from public.returns
                    where order_id in (select id from public.orders where customer_id = %s)
                    """,
                    (user_id,),
                )
                db.execute(
                    """
                    delete from public.order_cancellations
                    where order_id in (select id from public.orders where customer_id = %s)
                    """,
                    (user_id,),
                )
                db.execute(
                    "delete from public.payments where order_id in (select id from public.orders where customer_id = %s)",
                    (user_id,),
                )
                db.execute("alter table shoppilot_ticket.order_facts disable trigger order_facts_immutable")
                db.execute(
                    "delete from shoppilot_ticket.order_facts where order_id in (select id from public.orders where customer_id = %s)",
                    (user_id,),
                )
                db.execute("alter table shoppilot_ticket.order_facts enable trigger order_facts_immutable")
                db.execute(
                    "delete from public.ticket_messages where ticket_id in (select id from public.tickets where customer_id = %s)",
                    (user_id,),
                )
                db.execute(
                    "delete from shoppilot_ticket.jobs where ticket_id in (select id from public.tickets where customer_id = %s)",
                    (user_id,),
                )
                db.execute("delete from public.tickets where customer_id = %s", (user_id,))
                db.execute(
                    "delete from public.order_items where order_id in (select id from public.orders where customer_id = %s)",
                    (user_id,),
                )
                db.execute("delete from public.orders where customer_id = %s", (user_id,))
                auth.delete(f"/auth/v1/admin/users/{user_id}")


def _seed_delivered_order(
    db,
    *,
    customer_id: str,
    total: Decimal = Decimal("450.00"),
    currency: str = "INR",
    delivered_days_ago: int = 5,
    created_days_ago: int | None = None,
    with_payment: bool = True,
    with_delivery_audit: bool = True,
    status: str = "delivered",
) -> tuple[str, str]:
    product_id, stock = db.execute(
        "select id::text, stock from public.products where stock >= 10 order by id limit 1"
    ).fetchone()
    now = datetime.now(timezone.utc)
    delivered_at = now - timedelta(days=delivered_days_ago)
    created_at = now - timedelta(days=created_days_ago if created_days_ago is not None else max(delivered_days_ago + 2, 2))
    order_id = db.execute(
        """
        insert into public.orders (customer_id, status, total, currency, created_at, updated_at)
        values (%s, %s::public.order_status, %s, %s, %s, %s)
        returning id::text
        """,
        (customer_id, status, total, currency, created_at, delivered_at),
    ).fetchone()[0]
    db.execute(
        "insert into public.order_items (order_id, product_id, quantity, price) values (%s, %s, 1, %s)",
        (order_id, product_id, total),
    )
    if with_payment:
        db.execute(
            """
            insert into public.payments (order_id, customer_id, amount, currency, status, client_request_id, request_fingerprint)
            values (%s, %s, %s, %s, 'succeeded', %s, %s)
            """,
            (order_id, customer_id, total, currency, str(uuid4()), b"\x01" * 32),
        )
    if with_delivery_audit:
        db.execute(
            """
            insert into public.audit_logs (actor_id, actor_type, action, resource, metadata, created_at)
            values (null, 'admin', 'order.fulfilment_updated', 'public.orders', %s::jsonb, %s)
            """,
            (
                f'{{"order_id": "{order_id}", "previous_status": "shipped", "new_status": "delivered"}}',
                delivered_at,
            ),
        )
    return order_id, product_id


def test_eligible_delivered_order_return_creation_and_audit_and_stock(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]
    order_id, product_id = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("450.00"), currency="INR")
    stock_before = db.execute("select stock from public.products where id = %s", (product_id,)).fetchone()[0]

    req_id = str(uuid4())
    resp = client.post(
        f"/orders/{order_id}/returns",
        headers=headers_a,
        json={"client_request_id": req_id, "reason": "Item arrived damaged"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["replayed"] is False
    assert body["order"]["id"] == order_id
    assert body["order"]["status"] == "refunded"
    assert body["return_request"]["order_id"] == order_id
    assert body["return_request"]["customer_id"] == cust_a
    assert body["return_request"]["ticket_id"] is None
    assert body["return_request"]["reason"] == "Item arrived damaged"
    assert body["return_request"]["status"] == "completed"
    assert body["return_request"]["inventory_disposition"] == "pending_inspection"
    assert body["return_request"]["restocked_at"] is None
    assert body["refund_decision"]["currency"] == "INR"
    assert Decimal(str(body["refund_decision"]["calculated_amount"])) == Decimal("450.00")
    assert Decimal(str(body["refund_decision"]["reserved_amount"])) == Decimal("450.00")
    assert body["refund_decision"]["disposition"] == "internally_approved"
    assert body["refund_decision"]["reason"] == "within_limit"
    assert body["refund_decision"]["settlement"] == "settled"
    assert body["refund_decision"]["settled_at"] is not None
    assert body["refund_decision"]["settlement_ref"] is not None
    assert body["refund_decision"]["escalation_id"] is None

    stock_after = db.execute("select stock from public.products where id = %s", (product_id,)).fetchone()[0]
    assert stock_after == stock_before

    audits = db.execute(
        """
        select action, actor_id::text, actor_type::text
        from public.audit_logs
        where metadata->>'order_id' = %s
          and action in ('return.requested', 'refund_decision.created', 'refund.settled', 'return.completed', 'order.refunded')
        order by created_at, id
        """,
        (order_id,),
    ).fetchall()
    assert set(audits) == {
        ("return.requested", cust_a, "customer"),
        ("refund_decision.created", cust_a, "customer"),
        ("refund.settled", cust_a, "customer"),
        ("return.completed", cust_a, "customer"),
        ("order.refunded", cust_a, "customer"),
    }

    settled_count = db.execute(
        "select count(*) from shoppilot_ticket.refund_decisions where order_id = %s and settlement = 'settled'",
        (order_id,),
    ).fetchone()[0]
    assert settled_count == 1


def test_return_window_exact_boundary_and_expired(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]
    order_day30, _ = _seed_delivered_order(
        db, customer_id=cust_a, total=Decimal("300.00"), currency="INR", delivered_days_ago=30, created_days_ago=35
    )
    order_day31, _ = _seed_delivered_order(
        db, customer_id=cust_a, total=Decimal("300.00"), currency="INR", delivered_days_ago=31, created_days_ago=35
    )

    resp_ok = client.post(
        f"/orders/{order_day30}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Day 30 boundary"},
    )
    assert resp_ok.status_code == 201, resp_ok.text

    resp_expired = client.post(
        f"/orders/{order_day31}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Day 31 expired"},
    )
    assert resp_expired.status_code == 409
    assert resp_expired.headers.get("cache-control") == "no-store"
    assert db.execute("select count(*) from public.returns where order_id = %s", (order_day31,)).fetchone()[0] == 0


def test_missing_and_contradictory_delivery_evidence_rejected(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]
    # Delivered order created 1 day ago, but NO delivery audit log and NO order_facts.
    # Must NOT fall back to orders.created_at!
    order_no_delivery, _ = _seed_delivered_order(
        db,
        customer_id=cust_a,
        total=Decimal("200.00"),
        currency="INR",
        delivered_days_ago=1,
        created_days_ago=1,
        with_delivery_audit=False,
    )
    resp_missing = client.post(
        f"/orders/{order_no_delivery}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "No delivery timestamp"},
    )
    assert resp_missing.status_code == 409

    # Contradictory: two delivery audit logs at different times
    order_contradictory, _ = _seed_delivered_order(
        db, customer_id=cust_a, total=Decimal("200.00"), currency="INR", delivered_days_ago=3
    )
    db.execute(
        """
        insert into public.audit_logs (actor_id, actor_type, action, resource, metadata, created_at)
        values (null, 'admin', 'order.fulfilment_updated', 'public.orders', %s::jsonb, now() - interval '1 day')
        """,
        (f'{{"order_id": "{order_contradictory}", "previous_status": "shipped", "new_status": "delivered"}}',),
    )
    resp_contra = client.post(
        f"/orders/{order_contradictory}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Contradictory delivery"},
    )
    assert resp_contra.status_code == 409


@pytest.mark.parametrize("bad_status", ["pending", "confirmed", "processing", "shipped", "cancelled", "refunded"])
def test_ineligible_order_statuses_rejected(client, db, return_accounts, bad_status):
    cust_a, headers_a = return_accounts["customer_a"]
    order_id, _ = _seed_delivered_order(
        db,
        customer_id=cust_a,
        total=Decimal("250.00"),
        currency="INR",
        status=bad_status,
        with_payment=(bad_status != "pending"),
    )
    resp = client.post(
        f"/orders/{order_id}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Wrong status"},
    )
    assert resp.status_code == 409
    assert resp.headers.get("cache-control") == "no-store"


def test_foreign_order_unauthorized_roles_and_invalid_payloads(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]
    _cust_b, headers_b = return_accounts["customer_b"]
    _admin, headers_admin = return_accounts["admin"]

    order_id, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("250.00"), currency="INR")

    assert client.post(
        f"/orders/{order_id}/returns",
        json={"client_request_id": str(uuid4()), "reason": "Unauth"},
    ).status_code == 401

    resp_foreign = client.post(
        f"/orders/{order_id}/returns",
        headers=headers_b,
        json={"client_request_id": str(uuid4()), "reason": "Foreign customer"},
    )
    assert resp_foreign.status_code == 403
    assert resp_foreign.headers.get("cache-control") == "no-store"

    resp_admin = client.post(
        f"/orders/{order_id}/returns",
        headers=headers_admin,
        json={"client_request_id": str(uuid4()), "reason": "Admin not allowed"},
    )
    assert resp_admin.status_code == 403
    assert resp_admin.headers.get("cache-control") == "no-store"

    for bad_json in (
        {"client_request_id": str(uuid4()), "reason": "   "},
        {"client_request_id": str(uuid4())},
        {"client_request_id": str(uuid4()), "reason": "Damaged", "amount": "10.00"},
        {"client_request_id": str(uuid4()), "reason": "Damaged", "inventory_disposition": "restocked"},
    ):
        bad_resp = client.post(f"/orders/{order_id}/returns", headers=headers_a, json=bad_json)
        assert bad_resp.status_code == 422
        assert bad_resp.headers.get("cache-control") == "no-store"


def test_active_and_completed_return_duplicate_protection(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]
    order_id, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("250.00"), currency="INR")

    first = client.post(
        f"/orders/{order_id}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "First return"},
    )
    assert first.status_code == 201

    # Second active return with new client_request_id -> 409
    second = client.post(
        f"/orders/{order_id}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Duplicate active return"},
    )
    assert second.status_code == 409

    # Mark first return completed and reject decision; completed-return duplicate protection must still block!
    return_id = first.json()["return_request"]["id"]
    decision_id = first.json()["refund_decision"]["id"]
    db.execute("update public.returns set status = 'completed' where id = %s", (return_id,))
    db.execute(
        "update shoppilot_ticket.refund_decisions set disposition = 'rejected', reason = 'ineligible', reserved_amount = 0, settlement = 'not_settled', settled_at = null, settlement_ref = null where id = %s",
        (decision_id,),
    )
    third = client.post(
        f"/orders/{order_id}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "After completed return"},
    )
    assert third.status_code == 409


def test_idempotent_replay_and_conflicting_replay(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]
    order1, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("300.00"), currency="INR")
    order2, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("300.00"), currency="INR")
    req_id = str(uuid4())

    first = client.post(
        f"/orders/{order1}/returns",
        headers=headers_a,
        json={"client_request_id": req_id, "reason": "Wrong color"},
    )
    assert first.status_code == 201

    replay = client.post(
        f"/orders/{order1}/returns",
        headers=headers_a,
        json={"client_request_id": req_id, "reason": "  Wrong color  "},
    )
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    assert replay.json()["return_request"]["id"] == first.json()["return_request"]["id"]
    assert replay.json()["refund_decision"]["id"] == first.json()["refund_decision"]["id"]

    # Changed reason under same request ID -> 409
    diff_reason = client.post(
        f"/orders/{order1}/returns",
        headers=headers_a,
        json={"client_request_id": req_id, "reason": "Changed reason"},
    )
    assert diff_reason.status_code == 409

    # Changed order under same request ID -> 409
    diff_order = client.post(
        f"/orders/{order2}/returns",
        headers=headers_a,
        json={"client_request_id": req_id, "reason": "Wrong color"},
    )
    assert diff_order.status_code == 409


def test_concurrent_return_creation_and_cross_order_request_id_race(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]
    order_same, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("300.00"), currency="INR")

    # 1. Two threads with different client_request_id on same order -> 1x 201, 1x 409
    barrier = threading.Barrier(2)

    def _post_return(oid: str, req_id: str):
        barrier.wait(timeout=5)
        return client.post(
            f"/orders/{oid}/returns",
            headers=headers_a,
            json={"client_request_id": req_id, "reason": "Concurrent return"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_post_return, order_same, str(uuid4()))
        f2 = pool.submit(_post_return, order_same, str(uuid4()))
        r1, r2 = f1.result(), f2.result()

    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [201, 409], (r1.text, r2.text)
    assert db.execute("select count(*) from public.returns where order_id = %s", (order_same,)).fetchone()[0] == 1

    # 2. Cross-order request-ID race -> same client_request_id targeting two different orders
    order_x, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("300.00"), currency="INR")
    order_y, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("300.00"), currency="INR")
    shared_req_id = str(uuid4())
    barrier2 = threading.Barrier(2)

    def _post_cross(oid: str):
        barrier2.wait(timeout=5)
        return client.post(
            f"/orders/{oid}/returns",
            headers=headers_a,
            json={"client_request_id": shared_req_id, "reason": "Cross order race"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fx = pool.submit(_post_cross, order_x)
        fy = pool.submit(_post_cross, order_y)
        rx, ry = fx.result(), fy.result()

    assert sorted([rx.status_code, ry.status_code]) == [201, 409], (rx.text, ry.text)


@pytest.mark.parametrize(
    ("currency", "amount", "expected_disposition", "expected_reason", "expect_escalation"),
    [
        ("INR", Decimal("499.99"), "internally_approved", "within_limit", False),
        ("INR", Decimal("500.00"), "internally_approved", "within_limit", False),
        ("INR", Decimal("500.01"), "pending_review", "above_limit", True),
        ("USD", Decimal("49.99"), "internally_approved", "within_limit", False),
        ("USD", Decimal("50.00"), "internally_approved", "within_limit", False),
        ("USD", Decimal("50.01"), "pending_review", "above_limit", True),
    ],
)
def test_pd04_inr_and_usd_thresholds_and_escalation(
    client, db, return_accounts, currency, amount, expected_disposition, expected_reason, expect_escalation
):
    cust_a, headers_a = return_accounts["customer_a"]
    order_id, _ = _seed_delivered_order(db, customer_id=cust_a, total=amount, currency=currency)

    resp = client.post(
        f"/orders/{order_id}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": f"Threshold {currency} {amount}"},
    )
    assert resp.status_code == 201, resp.text
    rd = resp.json()["refund_decision"]
    assert rd["currency"] == currency
    assert Decimal(str(rd["calculated_amount"])) == amount
    assert rd["disposition"] == expected_disposition
    assert rd["reason"] == expected_reason
    assert rd["settlement"] == ("settled" if expected_disposition == "internally_approved" else "not_settled")
    if expect_escalation:
        assert Decimal(str(rd["reserved_amount"])) == Decimal("0.00")
        assert rd["escalation_id"] is not None
        esc_row = db.execute(
            "select status, type from public.escalations where id = %s",
            (rd["escalation_id"],),
        ).fetchone()
        assert esc_row == ("pending", "refund_decision")
    else:
        assert Decimal(str(rd["reserved_amount"])) == amount
        assert rd["escalation_id"] is None


def test_missing_or_contradictory_financial_evidence_and_partial_refunds(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]

    # Missing payment -> 409
    order_unpaid, _ = _seed_delivered_order(
        db, customer_id=cust_a, total=Decimal("300.00"), currency="INR", with_payment=False
    )
    assert client.post(
        f"/orders/{order_unpaid}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "No payment"},
    ).status_code == 409

    # Partial historical refund (completed_external_refunds = 150.00 on 600.00 INR order -> 450.00 refundable <= 500.00)
    order_partial, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("600.00"), currency="INR")
    db.execute(
        """
        insert into shoppilot_ticket.order_facts (
            order_id, revision, origin, source_ref, currency, payment_state, payment_ref,
            settled_amount, completed_external_refunds, external_reservations
        )
        values (%s, 1, 'synthetic', %s, 'INR', 'settled', 'pay-ref-1', 600.00, 150.00, 0.00)
        """,
        (order_partial, f"src-{uuid4()}"),
    )
    resp_partial = client.post(
        f"/orders/{order_partial}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Remaining refundable balance"},
    )
    assert resp_partial.status_code == 201, resp_partial.text
    rd = resp_partial.json()["refund_decision"]
    assert Decimal(str(rd["calculated_amount"])) == Decimal("450.00")
    assert Decimal(str(rd["reserved_amount"])) == Decimal("450.00")
    assert rd["disposition"] == "internally_approved"

    # Zero refundable balance -> 409
    order_exhausted, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("400.00"), currency="INR")
    db.execute(
        """
        insert into shoppilot_ticket.order_facts (
            order_id, revision, origin, source_ref, currency, payment_state, payment_ref,
            settled_amount, completed_external_refunds, external_reservations
        )
        values (%s, 1, 'synthetic', %s, 'INR', 'settled', 'pay-ref-2', 400.00, 400.00, 0.00)
        """,
        (order_exhausted, f"src-{uuid4()}"),
    )
    assert client.post(
        f"/orders/{order_exhausted}/returns",
        headers=headers_a,
        json={"client_request_id": str(uuid4()), "reason": "Already refunded"},
    ).status_code == 409


def test_cross_workflow_refund_duplication_and_rollback(client, db, return_accounts):
    cust_a, headers_a = return_accounts["customer_a"]
    order_id, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("600.00"), currency="INR")

    # Existing ticket-based refund decision blocks duplicate return refund obligation
    ticket_id = db.execute(
        "insert into public.tickets (customer_id, order_id, subject) values (%s, %s, 'Refund ticket') returning id::text",
        (cust_a, order_id),
    ).fetchone()[0]
    job_id = db.execute(
        "insert into shoppilot_ticket.jobs (ticket_id, generation, source, status) values (%s, 1, 'created', 'queued') returning id::text",
        (ticket_id,),
    ).fetchone()[0]
    msg_id = db.execute(
        "insert into public.ticket_messages (ticket_id, sender_type, sender_id, content) values (%s, 'customer', %s, 'Please refund') returning id::text",
        (ticket_id, cust_a),
    ).fetchone()[0]
    policy_id = db.execute(
        """
        insert into shoppilot_ticket.return_policies (
            origin, version, currency, effective_from, effective_until, timezone_name,
            window_days, eligible_status, scope, exclude_final_sale, require_condition,
            require_packaging, include_tax, include_shipping, auto_approval_limit,
            approval_ref, approval_digest
        )
        values (
            'synthetic', 99, 'INR', now() - interval '30 days', now() + interval '30 days', 'UTC',
            30, 'delivered', 'whole_order', true, false, false, true, false, 500.00,
            'test-inr-policy', %s
        )
        on conflict (origin, currency, version) do update set approval_ref = excluded.approval_ref
        returning id::text
        """,
        (b"\x02" * 32,),
    ).fetchone()[0]
    try:
        db.execute(
            """
            insert into shoppilot_ticket.order_facts (
                order_id, revision, origin, source_ref, policy_id, purchased_at, currency
            )
            values (%s, 1, 'synthetic', %s, %s, now() - interval '5 days', 'INR')
            """,
            (order_id, f"src-{uuid4()}", policy_id),
        )
        db.execute(
            """
            insert into shoppilot_ticket.refund_decisions (
                ticket_id, job_id, order_id, facts_revision, policy_id, origin, currency,
                requested_scope, calculated_amount, disposition, reason, reserved_amount,
                confirmation_message_id, settlement
            )
            values (%s, %s, %s, 1, %s, 'synthetic', 'INR', 'whole_order', 600.00, 'pending_review', 'above_limit', 0.00, %s, 'not_settled')
            """,
            (ticket_id, job_id, order_id, policy_id, msg_id),
        )
        dup_resp = client.post(
            f"/orders/{order_id}/returns",
            headers=headers_a,
            json={"client_request_id": str(uuid4()), "reason": "Duplicate via return"},
        )
        assert dup_resp.status_code == 409
    finally:
        db.execute("delete from shoppilot_ticket.refund_decisions where order_id = %s", (order_id,))
        db.execute("alter table shoppilot_ticket.order_facts disable trigger order_facts_immutable")
        db.execute("delete from shoppilot_ticket.order_facts where order_id = %s", (order_id,))
        db.execute("alter table shoppilot_ticket.order_facts enable trigger order_facts_immutable")
        db.execute("alter table shoppilot_ticket.return_policies disable trigger return_policies_immutable")
        db.execute("delete from shoppilot_ticket.return_policies where id = %s", (policy_id,))
        db.execute("alter table shoppilot_ticket.return_policies enable trigger return_policies_immutable")

    # Transaction rollback test: force_rollback after initiate_order_return leaves 0 rows
    order_rb, _ = _seed_delivered_order(db, customer_id=cust_a, total=Decimal("600.00"), currency="INR")
    fp = hashlib.sha256(b"rollback-test").digest()
    with psycopg.connect(_admin_db_url()) as admin_conn:
        with admin_conn.transaction(force_rollback=True):
            row = admin_conn.execute(
                "select return_id, refund_decision_id, escalation_id from public.initiate_order_return(%s, %s, %s, %s, %s)",
                (cust_a, order_rb, "Rollback test", str(uuid4()), fp),
            ).fetchone()
            assert row[0] is not None and row[1] is not None and row[2] is not None

    assert db.execute("select count(*) from public.returns where order_id = %s", (order_rb,)).fetchone()[0] == 0
    assert db.execute("select count(*) from shoppilot_ticket.refund_decisions where order_id = %s", (order_rb,)).fetchone()[0] == 0
    assert db.execute(
        "select count(*) from public.audit_logs where metadata->>'order_id' = %s and action in ('return.requested', 'refund_decision.created', 'escalation.created')",
        (order_rb,),
    ).fetchone()[0] == 0
