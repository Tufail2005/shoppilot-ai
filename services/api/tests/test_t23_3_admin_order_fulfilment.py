"""Phase 23 (T-23.3) tests for administrator order fulfilment."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import os
from uuid import UUID, uuid4

import httpx
import psycopg
from psycopg_pool import PoolTimeout
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.repositories import orders as orders_repository
from app.services import chat_tools
from tests.conftest import LOCAL_SUPABASE_URL
from tests.test_admin_overview import db  # noqa: F401


@pytest.fixture()
def fulfilment_accounts(db):
    key = os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    created: list[str] = []
    accounts: dict[str, tuple[str, dict[str, str]]] = {}
    with httpx.Client(base_url=LOCAL_SUPABASE_URL, headers=headers, timeout=10) as auth:
        try:
            for name, role in (("customer", "customer"), ("admin", "admin")):
                email = f"fulfil-{name}-{uuid4()}@example.test"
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
                db.execute("delete from public.orders where customer_id = %s", (user_id,))
                auth.delete(f"/auth/v1/admin/users/{user_id}")


@pytest.fixture()
def isolated_order_factory(db):
    created_product_ids: list[UUID] = []
    created_order_ids: list[UUID] = []

    def _create(
        customer_id: str,
        *,
        status: str = "confirmed",
        price: str = "299.00",
        currency: str = "INR",
        quantity: int = 2,
    ) -> str:
        pid = uuid4()
        sku = f"T233-{pid.hex[:8]}"
        total = (Decimal(price) * quantity).quantize(Decimal("0.01"))
        db.execute(
            """
            INSERT INTO public.products (id, sku, name, description, price, stock, category, currency)
            VALUES (%s, %s, %s, 'T-23.3 test product', %s, 10, 'Clothing', %s)
            """,
            (pid, sku, f"Product {sku}", Decimal(price), currency),
        )
        created_product_ids.append(pid)

        oid = uuid4()
        db.execute(
            """
            INSERT INTO public.orders (id, customer_id, status, total, currency)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (oid, UUID(customer_id), status, total, currency),
        )
        created_order_ids.append(oid)

        db.execute(
            """
            INSERT INTO public.order_items (order_id, product_id, quantity, price)
            VALUES (%s, %s, %s, %s)
            """,
            (oid, pid, quantity, Decimal(price)),
        )
        return str(oid)

    try:
        yield _create
    finally:
        for oid in created_order_ids:
            db.execute("delete from public.audit_logs where metadata->>'order_id' = %s", (str(oid),))
            db.execute("delete from public.orders where id = %s", (oid,))
        for pid in created_product_ids:
            db.execute("delete from public.products where id = %s", (pid,))


def test_admin_fulfilment_sequence_audit_and_customer_visibility(
    client: TestClient,
    db,
    fulfilment_accounts,
    isolated_order_factory,
):
    customer_id, customer_headers = fulfilment_accounts["customer"]
    admin_id, admin_headers = fulfilment_accounts["admin"]
    order_id = isolated_order_factory(customer_id, status="confirmed", price="395.00", currency="INR", quantity=2)

    expected_sequence = [
        ("confirmed", "processing"),
        ("processing", "shipped"),
        ("shipped", "delivered"),
    ]

    for prev_status, next_status in expected_sequence:
        resp = client.post(
            f"/admin/orders/{order_id}/status",
            headers=admin_headers,
            json={"status": next_status},
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("cache-control") == "no-store"
        body = resp.json()
        assert body["id"] == order_id
        assert body["status"] == next_status
        assert body["currency"] == "INR"
        assert body["total"] == "790.00"
        assert len(body["items"]) == 1
        assert "customer_label" in body

        # Customer order detail and order history reflect the updated status.
        detail_resp = client.get(f"/orders/{order_id}?customer_view=true", headers=customer_headers)
        assert detail_resp.status_code == 200, detail_resp.text
        assert detail_resp.json()["status"] == next_status

        list_resp = client.get("/orders?customer_view=true", headers=customer_headers)
        assert list_resp.status_code == 200, list_resp.text
        matching = [row for row in list_resp.json()["items"] if row["id"] == order_id]
        assert len(matching) == 1
        assert matching[0]["status"] == next_status

    audit_rows = db.execute(
        """
        SELECT actor_id, actor_type::text, action, resource, metadata
        FROM public.audit_logs
        WHERE metadata->>'order_id' = %s
        ORDER BY created_at ASC, id ASC
        """,
        (order_id,),
    ).fetchall()
    assert len(audit_rows) == 3
    for (actor_id, actor_type, action, resource, metadata), (prev_s, next_s) in zip(
        audit_rows, expected_sequence, strict=True
    ):
        assert str(actor_id) == admin_id
        assert actor_type == "admin"
        assert action == "order.fulfilment_updated"
        assert resource == "public.orders"
        assert metadata == {
            "order_id": order_id,
            "previous_status": prev_s,
            "new_status": next_s,
        }


@pytest.mark.parametrize(
    ("initial_status", "target_status"),
    [
        ("pending", "processing"),
        ("pending", "shipped"),
        ("pending", "delivered"),
        ("confirmed", "shipped"),
        ("confirmed", "delivered"),
        ("processing", "processing"),
        ("processing", "delivered"),
        ("shipped", "processing"),
        ("shipped", "shipped"),
        ("delivered", "processing"),
        ("delivered", "shipped"),
        ("delivered", "delivered"),
        ("cancelled", "processing"),
        ("cancelled", "shipped"),
        ("cancelled", "delivered"),
        ("refunded", "processing"),
        ("refunded", "shipped"),
        ("refunded", "delivered"),
    ],
)
def test_invalid_fulfilment_transitions_return_409_without_sql_leak(
    client: TestClient,
    db,
    fulfilment_accounts,
    isolated_order_factory,
    initial_status: str,
    target_status: str,
):
    customer_id, _ = fulfilment_accounts["customer"]
    _, admin_headers = fulfilment_accounts["admin"]
    order_id = isolated_order_factory(customer_id, status=initial_status)

    resp = client.post(
        f"/admin/orders/{order_id}/status",
        headers=admin_headers,
        json={"status": target_status},
    )
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert "orders_status_transition" not in detail
    assert "23514" not in detail
    assert "SELECT" not in detail

    row = db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(order_id),)).fetchone()
    assert row is not None and row[0] == initial_status
    audit_count = db.execute(
        "SELECT count(*) FROM public.audit_logs WHERE metadata->>'order_id' = %s",
        (order_id,),
    ).fetchone()[0]
    assert audit_count == 0


def test_fulfilment_authorization_and_strict_body_validation(
    client: TestClient,
    db,
    fulfilment_accounts,
    isolated_order_factory,
    monkeypatch,
):
    customer_id, customer_headers = fulfilment_accounts["customer"]
    _, admin_headers = fulfilment_accounts["admin"]
    order_id = isolated_order_factory(customer_id, status="confirmed")

    # 1. Unauthenticated -> 401
    unauth = client.post(f"/admin/orders/{order_id}/status", json={"status": "processing"})
    assert unauth.status_code == 401

    # 2. Customer -> 403
    cust_resp = client.post(
        f"/admin/orders/{order_id}/status",
        headers=customer_headers,
        json={"status": "processing"},
    )
    assert cust_resp.status_code == 403

    # 3. Non-admin / support-agent role -> 403
    from app.services import auth as auth_service

    async def fake_support_role(*args, **kwargs):
        return "support_agent"

    monkeypatch.setattr(auth_service, "get_user_role", fake_support_role)
    support_resp = client.post(
        f"/admin/orders/{order_id}/status",
        headers=admin_headers,
        json={"status": "processing"},
    )
    assert support_resp.status_code == 403
    monkeypatch.undo()

    # 4. Caller-supplied actor/role fields -> 422 (extra="forbid")
    for extra_payload in (
        {"status": "processing", "actor_id": customer_id},
        {"status": "processing", "role": "admin"},
        {"status": "processing", "customer_id": customer_id},
    ):
        resp = client.post(
            f"/admin/orders/{order_id}/status",
            headers=admin_headers,
            json=extra_payload,
        )
        assert resp.status_code == 422

    # 5. Invalid status / malformed payloads -> 422
    for bad_payload in (
        {},
        {"status": "pending"},
        {"status": "cancelled"},
        {"status": "refunded"},
        {"status": "packed"},
        {"status": 123},
    ):
        resp = client.post(
            f"/admin/orders/{order_id}/status",
            headers=admin_headers,
            json=bad_payload,
        )
        assert resp.status_code == 422

    # 6. Unknown order -> 404
    missing = client.post(
        f"/admin/orders/{uuid4()}/status",
        headers=admin_headers,
        json={"status": "processing"},
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Order not found"

    # 7. AI chat tools do not expose fulfilment
    tool_names = set(chat_tools.REGISTRY)
    assert not any("fulfil" in str(name).lower() or "advance_order" in str(name).lower() for name in tool_names)


def test_duplicate_and_concurrent_fulfilment_requests(
    client: TestClient,
    db,
    fulfilment_accounts,
    isolated_order_factory,
):
    customer_id, _ = fulfilment_accounts["customer"]
    _, admin_headers = fulfilment_accounts["admin"]
    order_id = isolated_order_factory(customer_id, status="confirmed")

    def _call():
        return client.post(
            f"/admin/orders/{order_id}/status",
            headers=admin_headers,
            json={"status": "processing"},
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_call) for _ in range(4)]
        responses = [f.result() for f in futures]

    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 409, 409, 409], [r.text for r in responses]

    # Sequential duplicate after transition also returns 409.
    dup = _call()
    assert dup.status_code == 409

    row = db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(order_id),)).fetchone()
    assert row is not None and row[0] == "processing"

    audit_count = db.execute(
        "SELECT count(*) FROM public.audit_logs WHERE metadata->>'order_id' = %s",
        (order_id,),
    ).fetchone()[0]
    assert audit_count == 1


def test_fulfilment_transaction_rollback_leaves_order_and_audit_unchanged(
    client: TestClient,
    db,
    fulfilment_accounts,
    isolated_order_factory,
    monkeypatch,
):
    customer_id, _ = fulfilment_accounts["customer"]
    _, admin_headers = fulfilment_accounts["admin"]
    order_id = isolated_order_factory(customer_id, status="confirmed")

    async def boom(*args, **kwargs):
        raise psycopg.OperationalError("simulated post-update failure")

    monkeypatch.setattr(orders_repository, "list_order_items", boom)
    resp = client.post(
        f"/admin/orders/{order_id}/status",
        headers=admin_headers,
        json={"status": "processing"},
    )
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Database temporarily unavailable."

    row = db.execute("SELECT status::text FROM public.orders WHERE id = %s", (UUID(order_id),)).fetchone()
    assert row is not None and row[0] == "confirmed"

    audit_count = db.execute(
        "SELECT count(*) FROM public.audit_logs WHERE metadata->>'order_id' = %s",
        (order_id,),
    ).fetchone()[0]
    assert audit_count == 0


def test_fulfilment_db_unavailable_returns_sanitized_503(
    client: TestClient,
    fulfilment_accounts,
    monkeypatch,
):
    _, admin_headers = fulfilment_accounts["admin"]

    class _UnavailablePool:
        def connection(self, *args, **kwargs):
            raise PoolTimeout("pool exhausted")

    monkeypatch.setattr(app.state, "db", _UnavailablePool())
    resp = client.post(
        f"/admin/orders/{uuid4()}/status",
        headers=admin_headers,
        json={"status": "processing"},
    )
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Database temporarily unavailable."}
    assert resp.headers.get("retry-after") == "1"
