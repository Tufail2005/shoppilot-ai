"""PostgreSQL integration and concurrency tests for Phase 25 (T-25.4) admin return disposition."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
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
def disposition_accounts(db):
    key = os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    created: list[str] = []
    accounts: dict[str, tuple[str, dict[str, str]]] = {}
    with httpx.Client(base_url=LOCAL_SUPABASE_URL, headers=headers, timeout=10) as auth:
        try:
            for name, role in (
                ("customer", "customer"),
                ("admin", "admin"),
            ):
                email = f"t25_4_{name}_{uuid4()}@example.test"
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
            db.commit()
            yield accounts
        finally:
            db.rollback()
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
                    delete from shoppilot_ticket.escalation_decisions
                    where order_id in (select id from public.orders where customer_id = %s)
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
                    "delete from public.order_items where order_id in (select id from public.orders where customer_id = %s)",
                    (user_id,),
                )
                db.execute("delete from public.orders where customer_id = %s", (user_id,))
                db.execute("delete from public.profiles where id = %s", (user_id,))
            db.execute(
                """
                delete from public.products p
                where p.category = 'testing'
                  and not exists (select 1 from public.order_items oi where oi.product_id = p.id)
                """
            )
            db.commit()


def _create_product(db, *, stock: int = 20, price: Decimal = Decimal("100.00")) -> str:
    row = db.execute(
        """
        insert into public.products (name, description, price, stock, category, sku)
        values (%s, 'Test product', %s, %s, 'testing', %s)
        returning id::text
        """,
        (f"Test Item {uuid4().hex[:8]}", price, stock, f"SKU-{uuid4().hex[:10]}"),
    ).fetchone()
    db.commit()
    return row[0]


def _create_delivered_order_and_return(
    client,
    db,
    *,
    customer_headers: dict[str, str],
    admin_headers: dict[str, str],
    items: list[tuple[str, int]],
) -> dict:
    order_resp = client.post(
        "/orders",
        headers=customer_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": pid, "quantity": qty} for pid, qty in items],
        },
    )
    assert order_resp.status_code in (200, 201), order_resp.text
    order_id = order_resp.json()["id"]

    pay_resp = client.post(
        f"/orders/{order_id}/payments",
        headers=customer_headers,
        json={"outcome": "succeeded", "client_request_id": str(uuid4())},
    )
    assert pay_resp.status_code == 201, pay_resp.text

    for next_status in ("processing", "shipped", "delivered"):
        tr_resp = client.post(
            f"/admin/orders/{order_id}/status",
            headers=admin_headers,
            json={"status": next_status},
        )
        assert tr_resp.status_code == 200, tr_resp.text

    ret_resp = client.post(
        f"/orders/{order_id}/returns",
        headers=customer_headers,
        json={"client_request_id": str(uuid4()), "reason": "Customer returned parcel"},
    )
    assert ret_resp.status_code == 201, ret_resp.text
    return ret_resp.json()


def test_admin_restocked_multi_product_and_financial_isolation(client, db, disposition_accounts):
    _, cust_headers = disposition_accounts["customer"]
    admin_id, admin_headers = disposition_accounts["admin"]

    p1 = _create_product(db, stock=10, price=Decimal("100.00"))
    p2 = _create_product(db, stock=25, price=Decimal("50.00"))

    ret_payload = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p1, 2), (p2, 5)],
    )
    order_id = ret_payload["order"]["id"]
    return_id = ret_payload["return_request"]["id"]
    assert ret_payload["return_request"]["inventory_disposition"] == "pending_inspection"
    assert ret_payload["return_request"]["restocked_at"] is None

    # Stock after order creation: p1 = 8, p2 = 20
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 8
    assert db.execute("select stock from public.products where id = %s", (p2,)).fetchone()[0] == 20

    refund_before = db.execute(
        "select id, disposition, settlement, reserved_amount, settled_at, settlement_ref "
        "from shoppilot_ticket.refund_decisions where order_id = %s",
        (order_id,),
    ).fetchone()
    payment_before = db.execute(
        "select id, status, amount, currency from public.payments where order_id = %s",
        (order_id,),
    ).fetchone()

    resp = client.post(
        f"/admin/returns/{return_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert resp.status_code == 200, resp.text
    assert "no-store" in resp.headers.get("cache-control", "").lower()
    body = resp.json()
    assert body["id"] == return_id
    assert body["order_id"] == order_id
    assert body["inventory_disposition"] == "restocked"
    assert body["restocked_at"] is not None

    # Exact stock restoration for both products
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 10
    assert db.execute("select stock from public.products where id = %s", (p2,)).fetchone()[0] == 25

    # Financial records remain untouched
    refund_after = db.execute(
        "select id, disposition, settlement, reserved_amount, settled_at, settlement_ref "
        "from shoppilot_ticket.refund_decisions where order_id = %s",
        (order_id,),
    ).fetchone()
    payment_after = db.execute(
        "select id, status, amount, currency from public.payments where order_id = %s",
        (order_id,),
    ).fetchone()
    assert refund_after == refund_before
    assert payment_after == payment_before

    # Audit log attribution
    audits = db.execute(
        """
        select actor_id::text, actor_type::text, action, resource, metadata
        from public.audit_logs
        where action = 'return.restocked'
          and metadata->>'return_id' = %s
        """,
        (return_id,),
    ).fetchall()
    assert len(audits) == 1
    assert audits[0][0] == admin_id
    assert audits[0][1] == "admin"
    assert audits[0][3] == "public.returns"
    assert audits[0][4]["inventory_disposition"] == "restocked"

    # Duplicate restock and conflicting damaged_discarded both return 409 and leave stock untouched
    dup_resp = client.post(
        f"/admin/returns/{return_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert dup_resp.status_code == 409

    conflict_resp = client.post(
        f"/admin/returns/{return_id}/disposition",
        headers=admin_headers,
        json={"disposition": "damaged_discarded"},
    )
    assert conflict_resp.status_code == 409

    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 10
    assert db.execute("select stock from public.products where id = %s", (p2,)).fetchone()[0] == 25


def test_admin_damaged_discarded_and_conflict_guards(client, db, disposition_accounts):
    _, cust_headers = disposition_accounts["customer"]
    admin_id, admin_headers = disposition_accounts["admin"]

    p1 = _create_product(db, stock=15, price=Decimal("600.00"))
    ret_payload = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p1, 1)],
    )
    return_id = ret_payload["return_request"]["id"]
    # > 500 INR so return is in 'requested' status awaiting escalation review
    assert ret_payload["return_request"]["status"] == "requested"
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 14

    resp = client.post(
        f"/admin/returns/{return_id}/disposition",
        headers=admin_headers,
        json={"disposition": "damaged_discarded"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["inventory_disposition"] == "damaged_discarded"
    assert body["restocked_at"] is None
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 14

    # Duplicate damaged_discarded and conflicting restocked return 409
    assert (
        client.post(
            f"/admin/returns/{return_id}/disposition",
            headers=admin_headers,
            json={"disposition": "damaged_discarded"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/admin/returns/{return_id}/disposition",
            headers=admin_headers,
            json={"disposition": "restocked"},
        ).status_code
        == 409
    )
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 14

    audits = db.execute(
        "select actor_id::text, action from public.audit_logs where metadata->>'return_id' = %s and action in ('return.restocked', 'return.damaged_discarded')",
        (return_id,),
    ).fetchall()
    assert len(audits) == 1
    assert audits[0] == (admin_id, "return.damaged_discarded")


def test_authz_unknown_id_and_injected_fields(client, db, disposition_accounts):
    _, cust_headers = disposition_accounts["customer"]
    _, admin_headers = disposition_accounts["admin"]

    p1 = _create_product(db, stock=10, price=Decimal("100.00"))
    ret_payload = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p1, 1)],
    )
    return_id = ret_payload["return_request"]["id"]

    # Unauthenticated -> 401
    assert (
        client.post(
            f"/admin/returns/{return_id}/disposition",
            json={"disposition": "restocked"},
        ).status_code
        == 401
    )

    # Customer -> 403
    assert (
        client.post(
            f"/admin/returns/{return_id}/disposition",
            headers=cust_headers,
            json={"disposition": "restocked"},
        ).status_code
        == 403
    )

    # Unknown return ID -> 404
    assert (
        client.post(
            f"/admin/returns/{uuid4()}/disposition",
            headers=admin_headers,
            json={"disposition": "restocked"},
        ).status_code
        == 404
    )

    # Injected fields -> 422
    for extra in (
        {"quantity": 99},
        {"product_id": p1},
        {"customer_id": str(uuid4())},
        {"role": "admin"},
        {"refund_amount": "999.00"},
        {"settlement": "settled"},
        {"restocked_at": datetime.now(timezone.utc).isoformat()},
    ):
        resp = client.post(
            f"/admin/returns/{return_id}/disposition",
            headers=admin_headers,
            json={"disposition": "restocked", **extra},
        )
        assert resp.status_code == 422, f"Expected 422 for {extra}, got {resp.status_code}"

    # Stock remained unchanged at 9
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 9


def test_invalid_lifecycle_states_and_restoration_marker_protection(client, db, disposition_accounts):
    cust_id, cust_headers = disposition_accounts["customer"]
    _, admin_headers = disposition_accounts["admin"]

    # 1. Rejected return cannot be disposed (409)
    p1 = _create_product(db, stock=10, price=Decimal("600.00"))
    ret_payload = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p1, 1)],
    )
    rejected_return_id = ret_payload["return_request"]["id"]
    esc_id = ret_payload["refund_decision"]["escalation_id"]
    fp = client.get(f"/admin/escalations/{esc_id}", headers=admin_headers).json()["proposal"]["fingerprint"]
    reject_resp = client.post(
        f"/admin/escalations/{esc_id}/reject",
        headers=admin_headers,
        json={
            "expected_fingerprint": fp,
            "client_request_id": str(uuid4()),
            "reason": "Return rejected in review",
        },
    )
    assert reject_resp.status_code in (200, 201), reject_resp.text

    disp_rejected = client.post(
        f"/admin/returns/{rejected_return_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert disp_rejected.status_code == 409
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 9

    # 2. Order with existing stock_restored_at cannot be restocked again (409)
    p2 = _create_product(db, stock=10, price=Decimal("100.00"))
    ret2 = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p2, 2)],
    )
    order2_id = ret2["order"]["id"]
    return2_id = ret2["return_request"]["id"]
    db.execute(
        "update public.orders set stock_restored_at = now() where id = %s",
        (order2_id,),
    )
    db.commit()

    disp_marked = client.post(
        f"/admin/returns/{return2_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert disp_marked.status_code == 409
    assert db.execute("select stock from public.products where id = %s", (p2,)).fetchone()[0] == 8

    # 3. Physically returned delivered order WITHOUT customer order.created audit log
    #    (non-cancellation provenance) IS permitted to restock under PD-07.
    p3 = _create_product(db, stock=10, price=Decimal("100.00"))
    order3_id = str(uuid4())
    return3_id = str(uuid4())
    db.execute(
        """
        insert into public.orders (id, customer_id, status, total, currency)
        values (%s, %s, 'delivered', 200.00, 'INR')
        """,
        (order3_id, cust_id),
    )
    db.execute(
        """
        insert into public.order_items (order_id, product_id, quantity, price)
        values (%s, %s, 2, 100.00)
        """,
        (order3_id, p3),
    )
    db.execute(
        """
        insert into public.returns (
            id, order_id, customer_id, reason, status, inventory_disposition,
            client_request_id, request_fingerprint
        )
        values (%s, %s, %s, 'Physical return without order.created audit', 'approved', 'pending_inspection', %s, %s)
        """,
        (return3_id, order3_id, cust_id, str(uuid4()), b"\x01" * 32),
    )
    db.commit()

    disp_physical = client.post(
        f"/admin/returns/{return3_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert disp_physical.status_code == 200, disp_physical.text
    assert disp_physical.json()["inventory_disposition"] == "restocked"
    assert db.execute("select stock from public.products where id = %s", (p3,)).fetchone()[0] == 12


@pytest.mark.parametrize("second_disposition", ["restocked", "damaged_discarded"])
def test_concurrent_dispositions_serialize_exactly_once(
    client, db, disposition_accounts, second_disposition: str
):
    _, cust_headers = disposition_accounts["customer"]
    admin_id, admin_headers = disposition_accounts["admin"]

    p1 = _create_product(db, stock=20, price=Decimal("100.00"))
    ret_payload = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p1, 3)],
    )
    return_id = ret_payload["return_request"]["id"]
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 17

    admin_url = _admin_db_url()
    barrier = threading.Barrier(2)

    def _call_dispose(disposition: str) -> tuple[str, int]:
        barrier.wait(timeout=10)
        with psycopg.connect(admin_url) as conn:
            try:
                with conn.transaction():
                    conn.execute(
                        "select * from public.dispose_order_return(%s::uuid, %s::uuid, %s::text)",
                        (UUID(admin_id), UUID(return_id), disposition),
                    )
                return disposition, 200
            except psycopg.errors.CheckViolation:
                return disposition, 409

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_call_dispose, "restocked")
        f2 = pool.submit(_call_dispose, second_disposition)
        results = [f1.result(timeout=15), f2.result(timeout=15)]

    statuses = [code for _, code in results]
    assert sorted(statuses) == [200, 409], results

    winner_disp = next(disp for disp, code in results if code == 200)
    final_stock = db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0]
    if winner_disp == "restocked":
        assert final_stock == 20
    else:
        assert final_stock == 17

    audits = db.execute(
        "select action from public.audit_logs where metadata->>'return_id' = %s and action like 'return.%%'",
        (return_id,),
    ).fetchall()
    # return.completed from auto-settled return + exactly 1 disposition audit
    disp_audits = [r[0] for r in audits if r[0] in ("return.restocked", "return.damaged_discarded")]
    assert len(disp_audits) == 1


def test_rollback_leaves_stock_and_audit_unchanged_and_privileges_locked(client, db, disposition_accounts):
    _, cust_headers = disposition_accounts["customer"]
    admin_id, admin_headers = disposition_accounts["admin"]

    p1 = _create_product(db, stock=12, price=Decimal("100.00"))
    ret_payload = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p1, 2)],
    )
    return_id = ret_payload["return_request"]["id"]
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 10

    admin_url = _admin_db_url()
    with psycopg.connect(admin_url) as conn:
        with conn.cursor() as cur:
            cur.execute("begin")
            cur.execute(
                "select * from public.dispose_order_return(%s::uuid, %s::uuid, 'restocked')",
                (UUID(admin_id), UUID(return_id)),
            )
            cur.execute("rollback")

    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 10
    ret_row = db.execute(
        "select inventory_disposition, restocked_at from public.returns where id = %s",
        (return_id,),
    ).fetchone()
    assert ret_row == ("pending_inspection", None)
    assert (
        db.execute(
            "select count(*) from public.audit_logs where metadata->>'return_id' = %s and action in ('return.restocked', 'return.damaged_discarded')",
            (return_id,),
        ).fetchone()[0]
        == 0
    )

    # Effective privileges check: only shoppilot_api (and superuser/owner) can execute; no UPDATE on tables
    for role_name in ("anon", "authenticated", "service_role", "public"):
        can_exec = db.execute(
            "select has_function_privilege(%s, 'public.dispose_order_return(uuid, uuid, text)', 'EXECUTE')",
            (role_name,),
        ).fetchone()[0]
        assert can_exec is False, f"{role_name} must not have EXECUTE on dispose_order_return"

    assert (
        db.execute(
            "select has_function_privilege('shoppilot_api', 'public.dispose_order_return(uuid, uuid, text)', 'EXECUTE')"
        ).fetchone()[0]
        is True
    )
    for table_name in ("public.returns", "public.orders", "public.products"):
        can_update = db.execute(
            "select has_table_privilege('shoppilot_api', %s, 'UPDATE')",
            (table_name,),
        ).fetchone()[0]
        assert can_update is False, f"shoppilot_api must not have UPDATE on {table_name}"


def test_cross_return_duplicate_restock_blocked_after_rejection(
    client, db, disposition_accounts
):
    """5-step sequence: restock return A -> reject refund A -> return B -> restock B must fail 409."""
    _, cust_headers = disposition_accounts["customer"]
    admin_id, admin_headers = disposition_accounts["admin"]

    p1 = _create_product(db, stock=10, price=Decimal("600.00"))
    ret_a = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p1, 2)],
    )
    order_id = ret_a["order"]["id"]
    return_a_id = ret_a["return_request"]["id"]
    escalation_a_id = ret_a["refund_decision"]["escalation_id"]
    assert ret_a["return_request"]["status"] == "requested"
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 8

    # Step 2: Admin restocks return A while it is requested
    restock_a = client.post(
        f"/admin/returns/{return_a_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert restock_a.status_code == 200, restock_a.text
    assert restock_a.json()["inventory_disposition"] == "restocked"
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 10
    assert (
        db.execute("select stock_restored_at from public.orders where id = %s", (order_id,)).fetchone()[0]
        is not None
    )

    # Step 3: Admin rejects return A's refund escalation
    esc_detail = client.get(f"/admin/escalations/{escalation_a_id}", headers=admin_headers)
    assert esc_detail.status_code == 200, esc_detail.text
    fp = esc_detail.json()["proposal"]["fingerprint"]
    rej_a = client.post(
        f"/admin/escalations/{escalation_a_id}/reject",
        headers=admin_headers,
        json={
            "expected_fingerprint": fp,
            "client_request_id": str(uuid4()),
            "reason": "Rejected after physical inspection",
        },
    )
    assert rej_a.status_code == 200, rej_a.text
    assert (
        db.execute("select status from public.returns where id = %s", (return_a_id,)).fetchone()[0]
        == "rejected"
    )

    # Step 4: Customer creates return B on the same delivered order
    ret_b_resp = client.post(
        f"/orders/{order_id}/returns",
        headers=cust_headers,
        json={"client_request_id": str(uuid4()), "reason": "Second return attempt"},
    )
    assert ret_b_resp.status_code == 201, ret_b_resp.text
    return_b_id = ret_b_resp.json()["return_request"]["id"]
    assert return_b_id != return_a_id

    # Step 5: Admin attempts to restock return B -> MUST fail 409 and stock stays 10
    restock_b = client.post(
        f"/admin/returns/{return_b_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert restock_b.status_code == 409, restock_b.text
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 10

    # Even if orders.stock_restored_at were NULL (legacy row), cross-return check still blocks restock B
    db.execute("update public.orders set stock_restored_at = null where id = %s", (order_id,))
    db.commit()
    restock_b_legacy = client.post(
        f"/admin/returns/{return_b_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert restock_b_legacy.status_code == 409, restock_b_legacy.text
    assert db.execute("select stock from public.products where id = %s", (p1,)).fetchone()[0] == 10


def test_banned_admin_rejected_in_dispose_order_return(
    client, db, disposition_accounts
):
    _, cust_headers = disposition_accounts["customer"]
    admin_id, admin_headers = disposition_accounts["admin"]

    p1 = _create_product(db, stock=10, price=Decimal("200.00"))
    ret_payload = _create_delivered_order_and_return(
        client,
        db,
        customer_headers=cust_headers,
        admin_headers=admin_headers,
        items=[(p1, 1)],
    )
    return_id = ret_payload["return_request"]["id"]

    db.execute(
        "update auth.users set banned_until = now() + interval '1 hour' where id = %s",
        (admin_id,),
    )
    db.commit()
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute(
                "select * from public.dispose_order_return(%s::uuid, %s::uuid, 'restocked')",
                (UUID(admin_id), UUID(return_id)),
            )
        db.rollback()
    finally:
        db.execute("update auth.users set banned_until = null where id = %s", (admin_id,))
        db.commit()

    # After unban, disposition succeeds normally
    ok_resp = client.post(
        f"/admin/returns/{return_id}/disposition",
        headers=admin_headers,
        json={"disposition": "restocked"},
    )
    assert ok_resp.status_code == 200, ok_resp.text
