"""Backend tests for shopping cart, order creation, concurrency, and AI support integration."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import chat_graph, chat_selection
from tests.conftest import LOCAL_SUPABASE_URL
from tests.test_admin_overview import db  # noqa: F401


@pytest.fixture()
def purchase_accounts(db):
    key = os.environ["TEST_SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    created = []
    accounts = {}
    with httpx.Client(base_url=LOCAL_SUPABASE_URL, headers=headers, timeout=10) as auth:
        try:
            for name, role in (("customer", "customer"), ("customer_two", "customer"), ("admin", "admin")):
                email = f"purchase-{name}-{uuid4()}@example.test"
                password = f"Aa1!{uuid4()}"
                response = auth.post(
                    "/auth/v1/admin/users",
                    json={"email": email, "password": password, "email_confirm": True},
                )
                assert response.status_code in (200, 201), response.text
                user_id = response.json()["id"]
                created.append(user_id)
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
                       or metadata->>'ticket_id' in (select id::text from public.tickets where customer_id = %s)
                       or metadata->>'order_id' in (select id::text from public.orders where customer_id = %s)
                    """,
                    (user_id, user_id, user_id),
                )
                db.execute("delete from public.cart_items where customer_id = %s", (user_id,))
                db.execute("delete from public.tickets where customer_id = %s", (user_id,))
                db.execute("delete from public.orders where customer_id = %s", (user_id,))
                auth.delete(f"/auth/v1/admin/users/{user_id}")


@pytest.fixture()
def isolated_products(db):
    created_product_ids = []

    def _create(*, sku: str | None = None, name: str = "Test Item", price: str = "19.99", stock: int = 5):
        pid = uuid4()
        sku_val = sku or f"SKU-TEST-{pid.hex[:8]}"
        db.execute(
            """
            INSERT INTO public.products (id, sku, name, description, price, stock, category)
            VALUES (%s, %s, %s, %s, %s, %s, 'Clothing')
            """,
            (pid, sku_val, name, "Test product", Decimal(price), stock),
        )
        created_product_ids.append(pid)
        return str(pid), sku_val

    try:
        yield _create
    finally:
        for pid in created_product_ids:
            db.execute("DELETE FROM public.cart_items WHERE product_id = %s", (pid,))
            db.execute(
                """
                DELETE FROM public.orders
                WHERE id IN (SELECT order_id FROM public.order_items WHERE product_id = %s)
                """,
                (pid,),
            )
            db.execute("DELETE FROM public.products WHERE id = %s", (pid,))


def test_cart_crud_isolation_and_validation(db, client, purchase_accounts, isolated_products):
    prod_id, prod_sku = isolated_products(name="Canvas Jacket", price="49.95", stock=3)
    _, cust_headers = purchase_accounts["customer"]
    _, other_headers = purchase_accounts["customer_two"]
    _, admin_headers = purchase_accounts["admin"]

    # Empty cart initially
    empty = client.get("/cart", headers=cust_headers)
    assert empty.status_code == 200
    assert empty.json() == {"items": [], "currency": "INR", "item_count": 0, "total_amount": "0.00"}

    # Unauthenticated mutation rejected
    assert client.get("/cart").status_code == 401
    assert client.post("/cart/items", json={"product_id": prod_id, "quantity": 1}).status_code == 401

    # Admin cannot manage a customer cart
    assert client.get("/cart", headers=admin_headers).status_code == 403
    assert client.post("/cart/items", headers=admin_headers, json={"product_id": prod_id, "quantity": 1}).status_code == 403

    # Invalid quantities rejected
    assert client.post("/cart/items", headers=cust_headers, json={"product_id": prod_id, "quantity": 0}).status_code == 422
    assert client.post("/cart/items", headers=cust_headers, json={"product_id": prod_id, "quantity": -2}).status_code == 422

    # Nonexistent product rejected
    assert client.post("/cart/items", headers=cust_headers, json={"product_id": str(uuid4()), "quantity": 1}).status_code == 404

    # Add valid product
    added = client.post("/cart/items", headers=cust_headers, json={"product_id": prod_id, "quantity": 1})
    assert added.status_code == 201, added.text
    item_id = added.json()["id"]
    assert added.json()["quantity"] == 1
    assert added.json()["subtotal"] == "49.95"

    # Adding same product twice increments quantity
    added_again = client.post("/cart/items", headers=cust_headers, json={"product_id": prod_id, "quantity": 2})
    assert added_again.status_code == 201
    assert added_again.json()["id"] == item_id
    assert added_again.json()["quantity"] == 3
    assert added_again.json()["subtotal"] == "149.85"

    # Stock was NOT deducted by adding to cart
    stock_after_cart = db.execute("SELECT stock FROM public.products WHERE id = %s", (prod_id,)).fetchone()[0]
    assert stock_after_cart == 3

    # Exceeding stock rejected
    exceed = client.post("/cart/items", headers=cust_headers, json={"product_id": prod_id, "quantity": 1})
    assert exceed.status_code == 409

    # Cross-account isolation: customer_two sees empty cart and cannot modify/delete customer's item
    other_cart = client.get("/cart", headers=other_headers)
    assert other_cart.status_code == 200
    assert other_cart.json()["items"] == []
    assert client.patch(f"/cart/items/{item_id}", json={"quantity": 1}, headers=other_headers).status_code == 404
    assert client.delete(f"/cart/items/{item_id}", headers=other_headers).status_code == 404

    # Update quantity
    updated = client.patch(f"/cart/items/{item_id}", headers=cust_headers, json={"quantity": 2})
    assert updated.status_code == 200
    assert updated.json()["quantity"] == 2
    assert updated.json()["subtotal"] == "99.90"

    # Update exceeding stock rejected
    assert client.patch(f"/cart/items/{item_id}", headers=cust_headers, json={"quantity": 4}).status_code == 409

    # Persist cart contents across GET
    persisted = client.get("/cart", headers=cust_headers).json()
    assert persisted["item_count"] == 2
    assert persisted["total_amount"] == "99.90"
    assert persisted["items"][0]["product_sku"] == prod_sku

    # Remove product
    deleted = client.delete(f"/cart/items/{item_id}", headers=cust_headers)
    assert deleted.status_code == 204
    assert client.get("/cart", headers=cust_headers).json()["items"] == []


def test_order_creation_cart_and_buy_now(db, client, purchase_accounts, isolated_products):
    p1_id, _ = isolated_products(name="Linen Shirt", price="29.99", stock=5)
    p2_id, _ = isolated_products(name="Wool Scarf", price="15.50", stock=4)
    _, cust_headers = purchase_accounts["customer"]
    _, other_headers = purchase_accounts["customer_two"]
    _, admin_headers = purchase_accounts["admin"]

    # Add both to cart
    assert client.post("/cart/items", headers=cust_headers, json={"product_id": p1_id, "quantity": 2}).status_code == 201
    assert client.post("/cart/items", headers=cust_headers, json={"product_id": p2_id, "quantity": 1}).status_code == 201

    # Direct Buy Now on p2 preserves cart items
    buy_now_req_id = str(uuid4())
    buy_now_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": p2_id, "quantity": 2, "expected_price": "15.50"}],
            "client_request_id": buy_now_req_id,
        },
    )
    assert buy_now_resp.status_code == 201, buy_now_resp.text
    buy_now_order = buy_now_resp.json()
    assert buy_now_order["status"] == "pending"
    assert buy_now_order["total"] == "31.00"
    assert len(buy_now_order["items"]) == 1
    assert buy_now_order["items"][0]["quantity"] == 2

    # Unrelated cart items are still intact
    cart_after_buy_now = client.get("/cart", headers=cust_headers).json()
    assert len(cart_after_buy_now["items"]) == 2

    # Idempotent replay returns 200 with same order and does not double-deduct stock
    replay_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": p2_id, "quantity": 2, "expected_price": "15.50"}],
            "client_request_id": buy_now_req_id,
        },
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json()["id"] == buy_now_order["id"]
    p2_stock = db.execute("SELECT stock FROM public.products WHERE id = %s", (p2_id,)).fetchone()[0]
    assert p2_stock == 2

    # Same client_request_id with different payload is rejected with 409
    conflict_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": p2_id, "quantity": 1, "expected_price": "15.50"}],
            "client_request_id": buy_now_req_id,
        },
    )
    assert conflict_resp.status_code == 409

    # Multi-product cart order creation
    cart_order_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "cart",
            "items": [
                {"product_id": p1_id, "quantity": 2, "expected_price": "29.99"},
                {"product_id": p2_id, "quantity": 1, "expected_price": "15.50"},
            ],
            "client_request_id": str(uuid4()),
        },
    )
    assert cart_order_resp.status_code == 201, cart_order_resp.text
    cart_order = cart_order_resp.json()
    assert cart_order["total"] == "75.48"
    assert len(cart_order["items"]) == 2

    # Cart cleared after cart checkout
    assert client.get("/cart", headers=cust_headers).json()["items"] == []

    # Stock deducted accurately
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (p1_id,)).fetchone()[0] == 3
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (p2_id,)).fetchone()[0] == 1

    # Immediately visible in customer history and admin workspace
    cust_list = client.get("/orders", headers=cust_headers, params={"order_id": cart_order["id"]})
    assert cust_list.status_code == 200
    assert cust_list.json()["total"] == 1
    assert client.get(f"/orders/{cart_order['id']}", headers=admin_headers).status_code == 200

    # Cross-customer isolation on newly created order
    assert client.get(f"/orders/{cart_order['id']}", headers=other_headers).status_code == 404

    # Customer can create a support ticket linked to the newly created order
    ticket_resp = client.post(
        "/tickets",
        headers=cust_headers,
        json={
            "subject": "Question about my new order",
            "description": "Checking status of my pending order.",
            "order_id": cart_order["id"],
            "client_request_id": str(uuid4()),
        },
    )
    assert ticket_resp.status_code == 201, ticket_resp.text
    assert ticket_resp.json()["order_id"] == cart_order["id"]


def test_order_security_rollback_and_price_change(db, client, purchase_accounts, isolated_products):
    p1_id, _ = isolated_products(name="Leather Belt", price="25.00", stock=3)
    p2_id, _ = isolated_products(name="Limited Hat", price="40.00", stock=1)
    _, cust_headers = purchase_accounts["customer"]
    other_id, _ = purchase_accounts["customer_two"]
    _, admin_headers = purchase_accounts["admin"]

    # Empty purchase rejected
    assert client.post("/orders", headers=cust_headers, json={"mode": "cart", "items": []}).status_code == 422

    # Invalid product rejected
    assert client.post(
        "/orders",
        headers=cust_headers,
        json={"mode": "buy_now", "items": [{"product_id": str(uuid4()), "quantity": 1}]},
    ).status_code == 404

    # Client-side price/customer/status manipulation rejected (extra="forbid")
    assert client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": p1_id, "quantity": 1}],
            "total": "0.01",
        },
    ).status_code == 422
    assert client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": p1_id, "quantity": 1}],
            "customer_id": other_id,
        },
    ).status_code == 422
    assert client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": p1_id, "quantity": 1}],
            "status": "delivered",
        },
    ).status_code == 422

    # Unauthenticated and admin order creation rejected
    assert client.post(
        "/orders",
        json={"mode": "buy_now", "items": [{"product_id": p1_id, "quantity": 1}]},
    ).status_code == 401
    assert client.post(
        "/orders",
        headers=admin_headers,
        json={"mode": "buy_now", "items": [{"product_id": p1_id, "quantity": 1}]},
    ).status_code == 403

    # Atomic rollback: p1 has stock, p2 has insufficient stock -> neither is deducted, cart preserved
    assert client.post("/cart/items", headers=cust_headers, json={"product_id": p1_id, "quantity": 2}).status_code == 201
    assert client.post("/cart/items", headers=cust_headers, json={"product_id": p2_id, "quantity": 1}).status_code == 201

    fail_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "cart",
            "items": [
                {"product_id": p1_id, "quantity": 2, "expected_price": "25.00"},
                {"product_id": p2_id, "quantity": 2, "expected_price": "40.00"},
            ],
        },
    )
    assert fail_resp.status_code == 409
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (p1_id,)).fetchone()[0] == 3
    assert db.execute("SELECT stock FROM public.products WHERE id = %s", (p2_id,)).fetchone()[0] == 1
    assert len(client.get("/cart", headers=cust_headers).json()["items"]) == 2

    # Price change before confirmation returns 409 PRICE_CHANGED with updated prices
    db.execute("UPDATE public.products SET price = 30.00 WHERE id = %s", (p1_id,))
    price_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "cart",
            "items": [
                {"product_id": p1_id, "quantity": 2, "expected_price": "25.00"},
                {"product_id": p2_id, "quantity": 1, "expected_price": "40.00"},
            ],
        },
    )
    assert price_resp.status_code == 409
    detail = price_resp.json()["detail"]
    assert detail["code"] == "PRICE_CHANGED"
    assert detail["total"] == "100.00"
    assert len(client.get("/cart", headers=cust_headers).json()["items"]) == 2

    # Confirming with updated price succeeds
    ok_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "cart",
            "items": [
                {"product_id": p1_id, "quantity": 2, "expected_price": "30.00"},
                {"product_id": p2_id, "quantity": 1, "expected_price": "40.00"},
            ],
        },
    )
    assert ok_resp.status_code == 201
    assert ok_resp.json()["total"] == "100.00"


def test_concurrent_purchases_prevent_overselling(db, client, purchase_accounts, isolated_products):
    p_id, _ = isolated_products(name="Rare Sneakers", price="120.00", stock=1)
    _, h1 = purchase_accounts["customer"]
    _, h2 = purchase_accounts["customer_two"]

    def attempt(headers):
        return client.post(
            "/orders",
            headers=headers,
            json={
                "mode": "buy_now",
                "items": [{"product_id": p_id, "quantity": 1, "expected_price": "120.00"}],
                "client_request_id": str(uuid4()),
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1, r2 = list(pool.map(attempt, [h1, h2]))

    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses == [201, 409], f"Expected one 201 and one 409, got {statuses}"
    remaining = db.execute("SELECT stock FROM public.products WHERE id = %s", (p_id,)).fetchone()[0]
    assert remaining == 0


def test_chat_rejects_purchase_requests_with_catalogue_and_cart_guidance():
    for prompt in (
        "buy a jacket",
        "Buy an Classic Black T-Shirt for me and place the order.",
        "please purchase 2 shirts",
        "place an order for SKU-123",
        "add this to my cart",
        "checkout now",
    ):
        normalized = chat_selection.normalized_request(prompt)
        assert chat_selection.unsupported_action(normalized) == "purchase", prompt

    assert "/products" in chat_graph.ReplyTemplate.PURCHASE.value
    assert "/cart" in chat_graph.ReplyTemplate.PURCHASE.value

    for lookup in (
        "show my orders",
        "order status",
        "order history",
    ):
        normalized = chat_selection.normalized_request(lookup)
        assert chat_selection.unsupported_action(normalized) is None, lookup


def test_inr_quantity_pricing_and_historical_order_currency(db, client, purchase_accounts, isolated_products):
    p_id, _ = isolated_products(name="INR Running Jacket", price="790.00", stock=10)
    _, cust_headers = purchase_accounts["customer"]

    # Cart subtotal and total for qty 3 at 790.00 INR
    add_resp = client.post("/cart/items", headers=cust_headers, json={"product_id": p_id, "quantity": 3})
    assert add_resp.status_code == 201
    assert add_resp.json()["currency"] == "INR"
    assert add_resp.json()["subtotal"] == "2370.00"

    cart_resp = client.get("/cart", headers=cust_headers)
    assert cart_resp.status_code == 200
    assert cart_resp.json()["currency"] == "INR"
    assert cart_resp.json()["total_amount"] == "2370.00"

    # Buy Now with qty 3 at 790.00 INR creates an INR order with total 2370.00
    order_resp = client.post(
        "/orders",
        headers=cust_headers,
        json={
            "mode": "buy_now",
            "items": [{"product_id": p_id, "quantity": 3, "expected_price": "790.00"}],
            "client_request_id": str(uuid4()),
        },
    )
    assert order_resp.status_code == 201
    order = order_resp.json()
    assert order["currency"] == "INR"
    assert order["total"] == "2370.00"
    assert order["items"][0]["price"] == "790.00"
    assert order["items"][0]["quantity"] == 3
    assert order["items"][0]["line_total"] == "2370.00"

    # Seeded historical order remains USD with original unmultiplied total
    seeded_order = client.get("/orders/20000000-0000-0000-0000-000000000001", headers=purchase_accounts["admin"][1])
    assert seeded_order.status_code == 200
    assert seeded_order.json()["currency"] == "USD"
    assert seeded_order.json()["total"] == "64.98"
