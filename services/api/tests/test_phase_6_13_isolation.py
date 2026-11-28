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
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.core import config
from app.repositories import orders as orders_repository
from app.repositories import ticket_messages as messages_repository
from app.repositories import tickets as tickets_repository
from app.services import orders as orders_service
from app.services import ownership
from app.services import tickets as tickets_service
from tests.conftest import ADMIN_DATABASE_URL, API_DATABASE_URL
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


def test_customer_view_never_widens_after_profile_promotion(client, monkeypatch):
    user = create_user(role="customer")
    headers = _auth(user.access_token)
    scope = {"customer_view": "true"}
    try:
        assert client.get("/me", headers=headers).json()["role"] == "customer"
        for path in ("/orders", "/tickets"):
            assert client.get(path, params=scope, headers=headers).json()["total"] == 0
        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            conn.execute("update public.profiles set role = 'admin' where id = %s", (user.id,))

        async def unexpected(*args, **kwargs):
            pytest.fail("A denied customer view queried associated rows")

        monkeypatch.setattr(orders_repository, "list_order_items", unexpected)
        monkeypatch.setattr(messages_repository, "list_messages", unexpected)
        for path in (
            "/orders", f"/orders/{CAROL_ORDER_ID}", "/tickets",
            f"/tickets/{CAROL_TICKET_ID}", f"/tickets/{CAROL_TICKET_ID}/messages",
        ):
            assert client.get(path, params=scope, headers=headers).status_code == 403
        assert client.get("/orders", headers=headers).json()["total"] > 0
        assert client.get("/tickets", headers=headers).json()["total"] > 0
    finally:
        delete_user(user)


def test_keyed_ticket_retries_share_one_committed_ticket_and_audit(client, admin_user, monkeypatch):
    owner = create_user(role="customer")
    other = create_user(role="customer")
    key = str(uuid.uuid4())
    headers = _auth(owner.access_token)
    try:
        order = create_order(owner)
        payload = {
            "subject": "  Order arrived damaged  ", "description": "   ",
            "order_id": order, "client_request_id": key,
        }
        original = tickets_repository.get_creation_attempt
        entrants = 0
        ready = asyncio.Event()

        async def synchronize(cursor, **kwargs):
            nonlocal entrants
            found = await original(cursor, **kwargs)
            if found is None and str(kwargs["customer_id"]) == owner.id:
                entrants += 1
                if entrants == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), timeout=5)
            return found

        with monkeypatch.context() as patch:
            patch.setattr(tickets_repository, "get_creation_attempt", synchronize)
            with ThreadPoolExecutor(max_workers=2) as executor:
                def submit(_):
                    return client.post("/tickets", json=payload, headers=headers)
                first, second = executor.map(submit, range(2))

        assert entrants == 2
        assert first.status_code == second.status_code == 201
        ticket = first.json()
        assert ticket == second.json()
        assert ticket["order_id"] == order
        assert ticket["assigned_to_type"] == "ai"
        assert ticket["status"] == "open"
        assert not {"client_request_id", "creation_fingerprint"} & ticket.keys()
        assert _audit_count(actor_id=owner.id, action="ticket.created") == 1

        changed = client.patch(
            f"/tickets/{ticket['id']}", json={"priority": "high"},
            headers=_auth(admin_user.access_token),
        )
        assert changed.status_code == 200
        # Simulate a response lost after commit: the next identical operation
        # returns the original id and the current ticket representation.
        replay = client.post("/tickets", headers=headers, json={**payload, "subject": payload["subject"].strip(), "description": None})
        assert replay.status_code == 201 and replay.json() == changed.json()
        conflict = client.post("/tickets", headers=headers, json={**payload, "subject": "Other issue"})
        assert conflict.status_code == 409
        assert "Other issue" not in conflict.text and key not in conflict.text

        other_headers = _auth(other.access_token)
        assert client.post("/tickets", headers=other_headers, json=payload).status_code == 404
        independent = client.post("/tickets", headers=other_headers, json={**payload, "order_id": None})
        assert independent.status_code == 201 and independent.json()["id"] != ticket["id"]
        assert _audit_count(actor_id=owner.id, action="ticket.created") == 1
        with psycopg.connect(ADMIN_DATABASE_URL) as conn:
            meta, = conn.execute(
                "select metadata from public.audit_logs where actor_id = %s and action = 'ticket.created'",
                (owner.id,),
            ).fetchone()
            assert not {"subject", "description", "client_request_id", "creation_fingerprint"} & meta.keys()

        for assignment in ("client_request_id = gen_random_uuid()", "creation_fingerprint = null"):
            with psycopg.connect(API_DATABASE_URL) as conn:
                with pytest.raises(psycopg.errors.CheckViolation) as failure, conn.transaction():
                    conn.execute(f"update public.tickets set {assignment} where id = %s", (ticket["id"],))
                assert failure.value.diag.constraint_name == "tickets_creation_key_immutable"
        with psycopg.connect(API_DATABASE_URL) as conn:
            assert conn.execute(
                "select count(*) from public.tickets where customer_id = %s and client_request_id = %s",
                (owner.id, key),
            ).fetchone() == (1,)
            for candidate_key, fingerprint in ((key, None), (None, b"x" * 32), (key, b"x")):
                with pytest.raises(psycopg.errors.CheckViolation) as failure, conn.transaction():
                    conn.execute(
                        "insert into public.tickets (customer_id, subject, client_request_id, creation_fingerprint) "
                        "values (%s, 'Invalid key shape', %s, %s)",
                        (owner.id, candidate_key, fingerprint),
                    )
                assert failure.value.diag.constraint_name == "tickets_creation_key_shape"
    finally:
        delete_user(owner)
        delete_user(other)


def test_keyed_audit_failure_leaves_key_retryable_and_validation_sanitized(client, monkeypatch):
    user = create_user(role="customer")
    headers = _auth(user.access_token)
    payload = {"subject": "Audit retry", "client_request_id": str(uuid.uuid4())}
    try:
        malicious = "private-validation-test-value"
        for body in (
            {**payload, "client_request_id": malicious},
            {**payload, "creation_fingerprint": malicious},
            {**payload, "assigned_to_type": malicious},
        ):
            invalid = client.post("/tickets", headers=headers, json=body)
            assert invalid.status_code == 422 and malicious not in invalid.text

        async def fail_audit(*args, **kwargs):
            raise psycopg.OperationalError("test audit write failure")

        with monkeypatch.context() as patch:
            patch.setattr(tickets_service.audit_repository, "insert_audit_log", fail_audit)
            assert client.post("/tickets", headers=headers, json=payload).status_code == 503

        assert client.get("/tickets?customer_view=true", headers=headers).json()["total"] == 0
        assert _audit_count(actor_id=user.id, action="ticket.created") == 0
        assert client.post("/tickets", headers=headers, json=payload).status_code == 201
        assert _audit_count(actor_id=user.id, action="ticket.created") == 1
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
