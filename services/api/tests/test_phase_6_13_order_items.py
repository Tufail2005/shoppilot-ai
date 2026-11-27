"""Phase 6.13: order detail returns its line items.

Real PostgreSQL and real GoTrue JWTs: every request carries a token the
application verifies, and every fixture row is created through the
service role and removed afterwards. The order item contract is checked
against the database, not against the repository's own return value.

`price` is the historical purchase price on the order line. The current
product price is changed after purchase in one test to prove it is never
substituted. `product_name`/`product_sku` are the current product
attributes (no snapshot column exists).
"""

from contextlib import contextmanager
from decimal import Decimal

import psycopg
import pytest
from pydantic import SecretStr

from app.core import config
from tests.conftest import ADMIN_DATABASE_URL
from tests.security_support import (
    LOCAL_SERVICE_ROLE_KEY,
    LOCAL_SUPABASE_URL,
    create_order,
    create_order_item,
    create_product,
    create_user,
    delete_product,
    delete_user,
    require_stack,
    rest_client,
    service_headers,
)


@pytest.fixture(scope="module", autouse=True)
def _stack():
    require_stack()


@pytest.fixture(autouse=True)
def _real_local_auth(monkeypatch):
    monkeypatch.setattr(config.settings, "supabase_url", LOCAL_SUPABASE_URL)
    monkeypatch.setattr(
        config.settings,
        "supabase_service_role_key",
        SecretStr(LOCAL_SERVICE_ROLE_KEY),
    )


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@contextmanager
def _purchaser():
    """A temporary customer and product; cleanup respects the RESTRICT FK."""

    user = create_user()
    product_id = create_product()
    try:
        yield user, product_id
    finally:
        # Orders (and their items) are removed first: order_items keeps a
        # RESTRICT reference to products.
        delete_user(user)
        delete_product(product_id)


def _set_product(product_id: str, **fields) -> None:
    with rest_client() as http:
        response = http.patch(
            "/rest/v1/products",
            params={"id": f"eq.{product_id}"},
            json=fields,
            headers=service_headers(),
        )
        response.raise_for_status()


def test_detail_returns_historical_price_and_current_product_labels(client):
    with _purchaser() as (user, product_id):
        order_id = create_order(user, total=999.99)
        create_order_item(order_id, product_id, quantity=3, price="7.50")

        # After the purchase: a new catalogue price and a rename.
        _set_product(product_id, price=111.11, name="Renamed after purchase")

        response = client.get(
            f"/orders/{order_id}", headers=_auth(user.access_token)
        )

        assert response.status_code == 200, response.text
        body = response.json()

        # Stored total, never recomputed from the line items.
        assert body["total"] == "999.99"
        assert len(body["items"]) == 1
        item = body["items"][0]
        assert item["product_id"] == product_id
        assert item["product_name"] == "Renamed after purchase"
        assert item["product_sku"].startswith("SEC-")
        assert item["quantity"] == 3
        # Historical purchase price, not products.price (111.11).
        assert item["price"] == "7.50"
        assert item["line_total"] == "22.50"


def test_authorized_empty_order_returns_an_empty_item_list(client):
    user = create_user()
    try:
        order_id = create_order(user, total=0)
        response = client.get(
            f"/orders/{order_id}", headers=_auth(user.access_token)
        )
        assert response.status_code == 200, response.text
        assert response.json()["items"] == []
    finally:
        delete_user(user)


def test_list_stays_summary_only(client):
    with _purchaser() as (user, product_id):
        order_id = create_order(user)
        create_order_item(order_id, product_id)

        listing = client.get("/orders", headers=_auth(user.access_token))
        assert listing.status_code == 200, listing.text
        orders = listing.json()["items"]
        assert len(orders) == 1
        assert "items" not in orders[0]

        detail = client.get(
            f"/orders/{order_id}", headers=_auth(user.access_token)
        )
        assert "items" in detail.json()


def test_stored_total_may_differ_from_the_item_subtotal(client):
    with _purchaser() as (user, product_id):
        order_id = create_order(user, total=1.00)
        create_order_item(order_id, product_id, quantity=2, price="5.00")

        body = client.get(
            f"/orders/{order_id}", headers=_auth(user.access_token)
        ).json()

        assert body["total"] == "1.00"
        assert body["items"][0]["line_total"] == "10.00"


def test_line_total_uses_decimal_arithmetic_at_scale(client):
    with _purchaser() as (user, product_id):
        order_id = create_order(user)
        create_order_item(order_id, product_id, quantity=9999, price="9999.99")

        item = client.get(
            f"/orders/{order_id}", headers=_auth(user.access_token)
        ).json()["items"][0]

        assert Decimal(item["price"]) == Decimal("9999.99")
        assert Decimal(item["line_total"]) == Decimal("9999.99") * 9999
        assert item["line_total"] == "99989900.01"


def test_items_are_ordered_by_created_at_then_id(client):
    user = create_user()
    products = [create_product(name=f"Ordering probe {index}") for index in range(3)]
    try:
        order_id = create_order(user)
        for product_id in products:
            create_order_item(order_id, product_id)

        with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
            expected = [
                str(row[0])
                for row in conn.execute(
                    "select id from public.order_items where order_id = %s "
                    "order by created_at, id",
                    (order_id,),
                )
            ]

        first = client.get(
            f"/orders/{order_id}", headers=_auth(user.access_token)
        ).json()["items"]
        second = client.get(
            f"/orders/{order_id}", headers=_auth(user.access_token)
        ).json()["items"]

        assert [item["id"] for item in first] == expected
        assert [item["id"] for item in second] == expected
        assert len(first) == len(products)
    finally:
        delete_user(user)
        for product_id in products:
            delete_product(product_id)


def test_order_items_foreign_keys_are_restrict_and_not_null():
    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
        product_fk = conn.execute(
            """
            select pg_get_constraintdef(oid), confdeltype
            from pg_constraint
            where conrelid = 'public.order_items'::regclass
              and contype = 'f'
              and pg_get_constraintdef(oid) like '%REFERENCES products%'
            """
        ).fetchall()
        assert product_fk == [
            (
                "FOREIGN KEY (product_id) REFERENCES products(id) "
                "ON DELETE RESTRICT",
                "r",
            )
        ]

        nullable = conn.execute(
            "select is_nullable from information_schema.columns "
            "where table_schema = 'public' and table_name = 'order_items' "
            "and column_name = 'product_id'"
        ).fetchone()[0]
        assert nullable == "NO"
