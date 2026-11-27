"""Phase 6.9.2a SEC-01..SEC-04 regression tests through PostgREST.

Every request uses a real GoTrue JWT (or the anon key) exactly as a
browser would. Setup, verification and cleanup use the service-role key
so the tests can prove the database state is unchanged even when the
client request is denied.

Probes only touch rows created for the test (temporary users, orders,
tickets and products); seeded data is never modified.
"""

import pytest

from tests.security_support import (
    LOCAL_ANON_KEY,
    create_product,
    create_user,
    delete_product,
    delete_user,
    require_stack,
    rest_client,
    service_headers,
    user_headers,
)

DENIED_STATUSES = (401, 403)


@pytest.fixture(scope="module", autouse=True)
def _stack():
    require_stack()


@pytest.fixture(scope="module")
def customer():
    user = create_user(role="customer")
    yield user
    delete_user(user)


@pytest.fixture(scope="module")
def admin_user():
    user = create_user(role="admin")
    yield user
    delete_user(user)


@pytest.fixture(scope="module")
def probe_product():
    product_id = create_product()
    yield product_id
    delete_product(product_id)


def _denied(response) -> None:
    assert response.status_code in DENIED_STATUSES, (
        f"expected denial, got {response.status_code}: {response.text[:300]}"
    )


def _service_profile_role(user_id: str) -> str:
    with rest_client() as http:
        response = http.get(
            "/rest/v1/profiles",
            params={"id": f"eq.{user_id}", "select": "role"},
            headers=service_headers(),
        )
        response.raise_for_status()
        return response.json()[0]["role"]


def _service_product(product_id: str) -> dict:
    with rest_client() as http:
        response = http.get(
            "/rest/v1/products",
            params={"id": f"eq.{product_id}", "select": "name,price,stock"},
            headers=service_headers(),
        )
        response.raise_for_status()
        return response.json()[0]


def _service_count(table: str, user_id: str) -> int:
    with rest_client() as http:
        response = http.get(
            f"/rest/v1/{table}",
            params={"customer_id": f"eq.{user_id}", "select": "id"},
            headers=service_headers(),
        )
        response.raise_for_status()
        return len(response.json())


# ---------------------------------------------------------------------------
# SEC-03: profile role escalation
# ---------------------------------------------------------------------------


def test_customer_cannot_escalate_own_role(customer):
    with rest_client() as http:
        response = http.patch(
            "/rest/v1/profiles",
            params={"id": f"eq.{customer.id}"},
            json={"role": "admin"},
            headers={**user_headers(customer.access_token), "Prefer": "return=representation"},
        )
    _denied(response)
    assert _service_profile_role(customer.id) == "customer"


def test_customer_cannot_modify_other_profile(customer, admin_user):
    with rest_client() as http:
        response = http.patch(
            "/rest/v1/profiles",
            params={"id": f"eq.{admin_user.id}"},
            json={"full_name": "Hijacked"},
            headers=user_headers(customer.access_token),
        )
    _denied(response)

    with rest_client() as http:
        current = http.get(
            "/rest/v1/profiles",
            params={"id": f"eq.{admin_user.id}", "select": "full_name"},
            headers=service_headers(),
        )
        assert current.json()[0]["full_name"] != "Hijacked"


# ---------------------------------------------------------------------------
# SEC-01/02: no direct table reads for clients
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "table",
    ["profiles", "orders", "order_items", "tickets", "ticket_messages", "documents"],
)
def test_customer_cannot_read_tables(customer, table):
    with rest_client() as http:
        response = http.get(
            f"/rest/v1/{table}",
            params={"limit": 1},
            headers=user_headers(customer.access_token),
        )
    _denied(response)


@pytest.mark.parametrize(
    "table",
    ["profiles", "orders", "order_items", "tickets", "ticket_messages", "documents"],
)
def test_admin_cannot_read_tables_directly(admin_user, table):
    # Decision D2: the frontend uses FastAPI; no client role reads tables
    # through PostgREST, including admins.
    with rest_client() as http:
        response = http.get(
            f"/rest/v1/{table}",
            params={"limit": 1},
            headers=user_headers(admin_user.access_token),
        )
    _denied(response)


@pytest.mark.parametrize(
    "table", ["products", "profiles", "orders", "order_items"]
)
def test_anon_cannot_read_tables(table):
    with rest_client() as http:
        response = http.get(
            f"/rest/v1/{table}",
            params={"limit": 1},
            headers={"apikey": LOCAL_ANON_KEY},
        )
    _denied(response)


# ---------------------------------------------------------------------------
# SEC-04: product reads and writes
# ---------------------------------------------------------------------------


def test_customer_cannot_read_products(customer):
    with rest_client() as http:
        response = http.get(
            "/rest/v1/products",
            params={"limit": 1},
            headers=user_headers(customer.access_token),
        )
    _denied(response)


def test_anon_cannot_read_products():
    with rest_client() as http:
        response = http.get(
            "/rest/v1/products",
            params={"limit": 1},
            headers={"apikey": LOCAL_ANON_KEY},
        )
    _denied(response)


@pytest.mark.parametrize("credential", ["customer", "anon"])
def test_products_cannot_be_updated(customer, probe_product, credential):
    before = _service_product(probe_product)
    headers = (
        user_headers(customer.access_token)
        if credential == "customer"
        else {"apikey": LOCAL_ANON_KEY}
    )
    with rest_client() as http:
        response = http.patch(
            "/rest/v1/products",
            params={"id": f"eq.{probe_product}"},
            json={"price": 0.01, "stock": 0},
            headers=headers,
        )
    _denied(response)
    assert _service_product(probe_product) == before


@pytest.mark.parametrize("credential", ["customer", "anon"])
def test_products_cannot_be_inserted(customer, credential):
    headers = (
        user_headers(customer.access_token)
        if credential == "customer"
        else {"apikey": LOCAL_ANON_KEY}
    )
    with rest_client() as http:
        response = http.post(
            "/rest/v1/products",
            json={
                "sku": f"SEC-INSERT-{customer.id}",
                "name": "Injected",
                "price": 1,
                "stock": 1,
            },
            headers=headers,
        )
    _denied(response)

    with rest_client() as http:
        check = http.get(
            "/rest/v1/products",
            params={"sku": f"eq.SEC-INSERT-{customer.id}", "select": "id"},
            headers=service_headers(),
        )
        assert check.json() == []


@pytest.mark.parametrize("credential", ["customer", "anon"])
def test_products_cannot_be_deleted(customer, probe_product, credential):
    headers = (
        user_headers(customer.access_token)
        if credential == "customer"
        else {"apikey": LOCAL_ANON_KEY}
    )
    with rest_client() as http:
        response = http.delete(
            "/rest/v1/products",
            params={"id": f"eq.{probe_product}"},
            headers=headers,
        )
    _denied(response)
    assert _service_product(probe_product)["name"] == "Security Probe"


# ---------------------------------------------------------------------------
# SEC-01: no writes to orders/tickets
# ---------------------------------------------------------------------------


def test_customer_cannot_insert_orders_or_tickets(customer):
    orders_before = _service_count("orders", customer.id)
    tickets_before = _service_count("tickets", customer.id)

    with rest_client() as http:
        order_response = http.post(
            "/rest/v1/orders",
            json={"customer_id": customer.id, "status": "pending", "total": 5},
            headers=user_headers(customer.access_token),
        )
        ticket_response = http.post(
            "/rest/v1/tickets",
            json={"customer_id": customer.id, "subject": "Injected"},
            headers=user_headers(customer.access_token),
        )

    _denied(order_response)
    _denied(ticket_response)
    assert _service_count("orders", customer.id) == orders_before
    assert _service_count("tickets", customer.id) == tickets_before

