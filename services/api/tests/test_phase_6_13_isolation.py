"""Phase 6.13: authorization coverage gaps with real JWTs.

The application role bypasses RLS, so isolation must hold in the
application SQL. Every request here carries a real GoTrue token and the
database is real; dependency overrides are not used. Fixtures are
temporary users/rows and are removed afterwards.

New coverage in this phase:

* an unauthorized order request never reaches the item query,
* cross-customer ticket messages are denied without leaking content or
  the pagination total,
* a ticket cannot be linked to another customer's order, and the
  rejected request writes no ticket and no audit row,
* a denied ticket mutation writes no audit row,
* admin order detail includes items,
* unknown and removed roles fail closed in every service entry point.
"""

import asyncio
import uuid

import psycopg
import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.core import config
from app.repositories import orders as orders_repository
from app.services import orders as orders_service
from app.services import ownership
from app.services import tickets as tickets_service
from tests.conftest import ADMIN_DATABASE_URL
from tests.security_support import (
    LOCAL_SERVICE_ROLE_KEY,
    LOCAL_SUPABASE_URL,
    create_order,
    create_user,
    delete_user,
    require_stack,
    rest_client,
    service_headers,
)

CAROL_ORDER_ID = "20000000-0000-0000-0000-000000000004"
CAROL_TICKET_ID = "30000000-0000-0000-0000-000000000003"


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


@pytest.fixture(scope="module")
def customer():
    user = create_user(role="customer")
    order_id = create_order(user)
    yield user, order_id
    delete_user(user)


@pytest.fixture(scope="module")
def admin_user():
    user = create_user(role="admin")
    yield user
    delete_user(user)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _audit_count(*, actor_id: str, action: str) -> int:
    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
        return conn.execute(
            "select count(*) from public.audit_logs "
            "where actor_id = %s and action = %s",
            (actor_id, action),
        ).fetchone()[0]


def test_cross_customer_order_detail_and_list_are_scoped(client, customer):
    user, order_id = customer

    own = client.get(f"/orders/{order_id}", headers=_auth(user.access_token))
    assert own.status_code == 200, own.text
    assert own.json()["customer_id"] == user.id

    other = client.get(
        f"/orders/{CAROL_ORDER_ID}", headers=_auth(user.access_token)
    )
    assert other.status_code == 404
    assert other.json() == {"detail": "Order not found"}

    listing = client.get("/orders", headers=_auth(user.access_token))
    assert listing.status_code == 200
    assert all(
        item["customer_id"] == user.id for item in listing.json()["items"]
    )


def test_unauthorized_order_detail_never_reads_items(
    client, customer, monkeypatch
):
    user, _ = customer
    calls: list = []

    async def spy(*args, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(orders_repository, "list_order_items", spy)

    response = client.get(
        f"/orders/{CAROL_ORDER_ID}", headers=_auth(user.access_token)
    )

    assert response.status_code == 404
    assert calls == []


def test_authorized_order_detail_reads_items_exactly_once(
    client, customer, monkeypatch
):
    user, order_id = customer
    calls: list = []

    async def spy(*args, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(orders_repository, "list_order_items", spy)

    response = client.get(
        f"/orders/{order_id}", headers=_auth(user.access_token)
    )

    assert response.status_code == 200, response.text
    # One query for the page of items: no N+1 per item.
    assert calls == [{"order_id": uuid.UUID(order_id)}]


def test_cross_customer_ticket_messages_leak_nothing(client, customer):
    user, _ = customer

    response = client.get(
        f"/tickets/{CAROL_TICKET_ID}/messages",
        headers=_auth(user.access_token),
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Ticket not found"}


def test_ticket_cannot_link_another_customers_order(client, customer):
    user, _ = customer
    subject = f"Foreign order probe {uuid.uuid4().hex}"

    response = client.post(
        "/tickets",
        json={"subject": subject, "order_id": CAROL_ORDER_ID},
        headers=_auth(user.access_token),
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Order not found"}

    with psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=5) as conn:
        assert conn.execute(
            "select count(*) from public.tickets where subject = %s",
            (subject,),
        ).fetchone()[0] == 0

    assert _audit_count(actor_id=user.id, action="ticket.created") == 0


def test_denied_ticket_mutation_writes_no_audit_row(client, customer):
    user, _ = customer

    created = client.post(
        "/tickets",
        json={"subject": "Audit denial probe"},
        headers=_auth(user.access_token),
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]

    before = created.json()
    denied = client.patch(
        f"/tickets/{ticket_id}",
        json={"status": "closed"},
        headers=_auth(user.access_token),
    )

    assert denied.status_code == 403
    assert _audit_count(actor_id=user.id, action="ticket.updated") == 0

    current = client.get(
        f"/tickets/{ticket_id}", headers=_auth(user.access_token)
    ).json()
    assert current["status"] == before["status"]
    assert current["updated_at"] == before["updated_at"]


def test_admin_order_detail_includes_items(client, admin_user):
    response = client.get(
        f"/orders/{CAROL_ORDER_ID}", headers=_auth(admin_user.access_token)
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["product_sku"] == "BAG-001"


def test_valid_token_does_not_carry_its_old_admin_role(client):
    """The role is read from the profile on every request, not the token."""

    user = create_user(role="admin")
    try:
        allowed = client.get(
            f"/orders/{CAROL_ORDER_ID}", headers=_auth(user.access_token)
        )
        assert allowed.status_code == 200, allowed.text

        with rest_client() as http:
            demoted = http.patch(
                "/rest/v1/profiles",
                params={"id": f"eq.{user.id}"},
                json={"role": "customer"},
                headers=service_headers(),
            )
            demoted.raise_for_status()

        # Same token, still valid: the server re-reads the profile and
        # the order is now invisible.
        denied = client.get(
            f"/orders/{CAROL_ORDER_ID}", headers=_auth(user.access_token)
        )
        assert denied.status_code == 404
        assert denied.json() == {"detail": "Order not found"}
    finally:
        delete_user(user)


# ---------------------------------------------------------------------------
# Fail closed for unknown and removed roles (no such role can exist in the
# enum today, so the branch is driven by a stub cursor).
# ---------------------------------------------------------------------------


class _RoleCursor:
    def __init__(self, role: str):
        self._role = role

    async def execute(self, sql, params=None):
        return None

    async def fetchone(self):
        return (self._role,)


@pytest.mark.parametrize("role", ["support_agent", "ghost"])
def test_unknown_roles_fail_closed(role):
    user_id = uuid.uuid4()
    order_id = uuid.uuid4()

    async def scenario():
        cursor = _RoleCursor(role)

        with pytest.raises(HTTPException) as listed:
            await orders_service.list_orders(
                cursor, user_id=user_id, limit=20, offset=0
            )
        with pytest.raises(HTTPException) as accessed:
            await ownership.assert_can_access_order(
                cursor, user_id=user_id, order_id=order_id
            )
        with pytest.raises(HTTPException) as ticketed:
            await tickets_service._get_role(cursor, user_id=user_id)

        return listed.value, accessed.value, ticketed.value

    failures = asyncio.run(scenario())
    assert [failure.status_code for failure in failures] == [403, 403, 403]
    assert all(
        failure.detail == "Insufficient permissions" for failure in failures
    )
