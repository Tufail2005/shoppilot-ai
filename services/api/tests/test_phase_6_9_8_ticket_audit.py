"""Phase 6.9.8: ticket description, transactional audit, isolation.

Layers:

* HTTP: the description contract and the ticket timestamps,
* database: the audit row written in the same transaction as the
  mutation, its actor class, and the rollback guarantee,
* privileges: the backend can insert audit rows and cannot read them,
* isolation with real JWTs: order lists, ticket lists and cross-customer
  admin updates.

The audit guarantee covers application mutation paths only. A direct
database update (migration, manual SQL, future worker) is not audited;
the trigger does not and cannot write an audit row for an unknown actor.
"""

import json
import os
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core import config
from app.repositories import audit as audit_repository
from tests.conftest import ADMIN_DATABASE_URL, TEST_USERS
from tests.security_support import (
    LOCAL_SERVICE_ROLE_KEY,
    LOCAL_SUPABASE_URL,
    create_order,
    create_user,
    delete_user,
    require_stack,
)

CUSTOMER_ID = TEST_USERS["customer"]
ADMIN_ID = TEST_USERS["admin"]
DATABASE_URL = os.environ["DATABASE_URL"]


def _connect():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=10)


def _create_ticket(
    *, status: str = "open", priority: str = "medium", subject: str | None = None
) -> str:
    with _connect() as conn:
        return str(
            conn.execute(
                "insert into public.tickets (customer_id, subject, status, priority) "
                "values (%s, %s, %s, %s) returning id",
                (CUSTOMER_ID, subject or f"P698 {uuid.uuid4()}", status, priority),
            ).fetchone()[0]
        )


def _delete_ticket(ticket_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "delete from public.audit_logs where metadata->>'ticket_id' = %s",
            (ticket_id,),
        )
        conn.execute("delete from public.tickets where id = %s", (ticket_id,))


def _row(ticket_id: str) -> tuple[str, str, object]:
    with _connect() as conn:
        return conn.execute(
            "select status::text, priority::text, updated_at "
            "from public.tickets where id = %s",
            (ticket_id,),
        ).fetchone()


def _audit_rows(ticket_id: str) -> list[tuple]:
    with _connect() as conn:
        return conn.execute(
            "select actor_id, actor_type::text, action, resource, metadata "
            "from public.audit_logs "
            "where metadata->>'ticket_id' = %s "
            "order by created_at, id",
            (ticket_id,),
        ).fetchall()


# ---------------------------------------------------------------------------
# Description and timestamps
# ---------------------------------------------------------------------------


def test_ticket_description_round_trips(customer_client: TestClient):
    subject = f"P698 description {uuid.uuid4()}"
    description = "  The parcel arrived damaged.  "

    created = customer_client.post(
        "/tickets", json={"subject": subject, "description": description}
    )
    assert created.status_code == 201, created.text
    body = created.json()

    try:
        assert body["description"] == "The parcel arrived damaged."
        assert body["created_at"] <= body["updated_at"]

        fetched = customer_client.get(f"/tickets/{body['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["description"] == "The parcel arrived damaged."

        with _connect() as conn:
            assert conn.execute(
                "select description from public.tickets where id = %s",
                (body["id"],),
            ).fetchone()[0] == "The parcel arrived damaged."
    finally:
        _delete_ticket(body["id"])


def test_whitespace_only_description_is_stored_as_null(
    customer_client: TestClient,
):
    created = customer_client.post(
        "/tickets",
        json={"subject": f"P698 blank description {uuid.uuid4()}", "description": "   "},
    )
    assert created.status_code == 201, created.text

    try:
        assert created.json()["description"] is None
    finally:
        _delete_ticket(created.json()["id"])


@pytest.mark.parametrize(
    "payload",
    [
        {"description": "x" * 5001},
        {"description": 123},
        {"description": ["not", "a", "string"]},
    ],
)
def test_invalid_description_is_rejected(
    customer_client: TestClient, payload
):
    response = customer_client.post(
        "/tickets",
        json={"subject": f"P698 invalid description {uuid.uuid4()}", **payload},
    )
    assert response.status_code == 422, response.text


# ---------------------------------------------------------------------------
# Audit: content and actor class
# ---------------------------------------------------------------------------


def test_creation_writes_one_audit_row_without_content(
    customer_client: TestClient,
):
    subject = f"P698 audit create {uuid.uuid4()}"
    description = "Sensitive customer narrative."

    created = customer_client.post(
        "/tickets", json={"subject": subject, "description": description}
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]

    try:
        rows = _audit_rows(ticket_id)
        assert len(rows) == 1

        actor_id, actor_type, action, resource, metadata = rows[0]
        assert actor_id == uuid.UUID(CUSTOMER_ID)
        assert actor_type == "customer"
        assert action == "ticket.created"
        assert resource == "public.tickets"
        assert metadata["ticket_id"] == ticket_id
        assert metadata["status"] == "open"
        assert metadata["priority"] == "medium"
        assert metadata["assigned_to_type"] == "ai"

        serialized = json.dumps(metadata)
        assert subject not in serialized
        assert description not in serialized
        assert "damaged" not in serialized
    finally:
        _delete_ticket(ticket_id)


def test_update_writes_one_audit_row_with_previous_and_new_values(
    admin_client: TestClient,
):
    ticket_id = _create_ticket(status="open", priority="medium")

    try:
        response = admin_client.patch(
            f"/tickets/{ticket_id}", json={"status": "in_progress"}
        )
        assert response.status_code == 200, response.text

        rows = _audit_rows(ticket_id)
        assert len(rows) == 1

        actor_id, actor_type, action, resource, metadata = rows[0]
        assert actor_id == uuid.UUID(ADMIN_ID)
        assert actor_type == "admin"
        assert action == "ticket.updated"
        assert resource == "public.tickets"
        assert metadata["changed_fields"] == ["status"]
        assert metadata["previous_status"] == "open"
        assert metadata["new_status"] == "in_progress"
    finally:
        _delete_ticket(ticket_id)


def test_noop_patch_writes_no_audit_row(admin_client: TestClient):
    ticket_id = _create_ticket(status="open", priority="medium")

    try:
        response = admin_client.patch(
            f"/tickets/{ticket_id}",
            json={"status": "open", "priority": "medium"},
        )
        assert response.status_code == 200
        assert _audit_rows(ticket_id) == []
    finally:
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# Audit: atomicity with the mutation
# ---------------------------------------------------------------------------


def test_create_rolls_back_when_audit_insertion_fails(
    customer_client: TestClient, monkeypatch
):
    async def boom(*args, **kwargs):
        raise RuntimeError("audit writer unavailable")

    monkeypatch.setattr(audit_repository, "insert_audit_log", boom)

    subject = f"P698 rollback create {uuid.uuid4()}"
    with pytest.raises(RuntimeError):
        customer_client.post(
            "/tickets", json={"subject": subject, "description": "rolled back"}
        )

    with _connect() as conn:
        assert conn.execute(
            "select count(*) from public.tickets where subject = %s",
            (subject,),
        ).fetchone()[0] == 0


def test_update_rolls_back_when_audit_insertion_fails(
    admin_client: TestClient, monkeypatch
):
    ticket_id = _create_ticket(status="open", priority="medium")

    try:
        before = _row(ticket_id)

        async def boom(*args, **kwargs):
            raise RuntimeError("audit writer unavailable")

        monkeypatch.setattr(audit_repository, "insert_audit_log", boom)

        with pytest.raises(RuntimeError):
            admin_client.patch(
                f"/tickets/{ticket_id}", json={"status": "in_progress"}
            )

        assert _row(ticket_id) == before
        assert _audit_rows(ticket_id) == []
    finally:
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# Audit: actor validation and grant exactness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "actor_type,actor_id",
    [
        ("customer", None),
        ("admin", None),
        ("ai", uuid.uuid4()),
        ("system", uuid.uuid4()),
        ("support_agent", uuid.uuid4()),
    ],
)
def test_invalid_actor_combinations_are_rejected(actor_type, actor_id):
    with pytest.raises(ValueError):
        audit_repository.validate_actor(
            actor_type=actor_type, actor_id=actor_id
        )


@pytest.mark.parametrize(
    "actor_type,actor_id",
    [("customer", uuid.uuid4()), ("admin", uuid.uuid4()), ("ai", None), ("system", None)],
)
def test_valid_actor_combinations_are_accepted(actor_type, actor_id):
    audit_repository.validate_actor(actor_type=actor_type, actor_id=actor_id)


def test_backend_role_can_insert_but_not_read_audit_rows():
    with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
        with conn.transaction(force_rollback=True):
            conn.execute(
                "insert into public.audit_logs (actor_type, action, resource) "
                "values ('system', 'p698.probe', 'public.tickets')"
            )

        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("select count(*) from public.audit_logs")


# ---------------------------------------------------------------------------
# Isolation with real JWTs
# ---------------------------------------------------------------------------


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _real_local_auth(monkeypatch):
    monkeypatch.setattr(config.settings, "supabase_url", LOCAL_SUPABASE_URL)
    monkeypatch.setattr(
        config.settings,
        "supabase_service_role_key",
        SecretStr(LOCAL_SERVICE_ROLE_KEY),
    )


@pytest.fixture(scope="module")
def jwt_customer():
    require_stack()
    user = create_user(role="customer")
    first = create_order(user)
    second = create_order(user)
    yield user, first, second

    with _connect() as conn:
        conn.execute(
            "delete from public.audit_logs where actor_id = %s", (user.id,)
        )
        conn.execute(
            "delete from public.audit_logs where metadata->>'ticket_id' in "
            "(select id::text from public.tickets where customer_id = %s)",
            (user.id,),
        )
    delete_user(user)


@pytest.fixture(scope="module")
def jwt_admin():
    require_stack()
    user = create_user(role="admin")
    yield user

    with _connect() as conn:
        conn.execute(
            "delete from public.audit_logs where actor_id = %s", (user.id,)
        )
    delete_user(user)


def test_customer_order_list_is_scoped(client, jwt_customer):
    user, first, second = jwt_customer

    response = client.get("/orders", headers=_auth(user.access_token))
    assert response.status_code == 200, response.text

    items = response.json()["items"]
    assert {item["id"] for item in items} == {first, second}
    assert all(item["customer_id"] == user.id for item in items)


def test_admin_order_list_includes_other_customers(client, jwt_admin, jwt_customer):
    _, first, _ = jwt_customer

    response = client.get("/orders", headers=_auth(jwt_admin.access_token))
    assert response.status_code == 200, response.text
    assert first in {item["id"] for item in response.json()["items"]}


def test_ticket_lists_are_scoped_by_role(client, jwt_admin, jwt_customer):
    user, _, _ = jwt_customer

    created = client.post(
        "/tickets",
        json={"subject": f"P698 jwt isolation {uuid.uuid4()}"},
        headers=_auth(user.access_token),
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]

    customer_listing = client.get("/tickets", headers=_auth(user.access_token))
    assert customer_listing.status_code == 200
    assert all(
        item["customer_id"] == user.id
        for item in customer_listing.json()["items"]
    )

    admin_listing = client.get("/tickets", headers=_auth(jwt_admin.access_token))
    assert admin_listing.status_code == 200
    assert ticket_id in {item["id"] for item in admin_listing.json()["items"]}


def test_admin_updates_another_customers_ticket_and_audits_it(
    client, jwt_admin, jwt_customer
):
    user, _, _ = jwt_customer

    created = client.post(
        "/tickets",
        json={"subject": f"P698 jwt update {uuid.uuid4()}"},
        headers=_auth(user.access_token),
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["id"]

    updated = client.patch(
        f"/tickets/{ticket_id}",
        json={"status": "in_progress"},
        headers=_auth(jwt_admin.access_token),
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "in_progress"

    rows = _audit_rows(ticket_id)
    actions = [(row[1], row[2]) for row in rows]
    assert actions == [("customer", "ticket.created"), ("admin", "ticket.updated")]


def test_demoted_legacy_account_is_a_plain_customer(
    demoted_agent_client: TestClient,
):
    response = demoted_agent_client.get("/tickets")
    assert response.status_code == 200
    assert all(
        item["customer_id"] == TEST_USERS["demoted_agent"]
        for item in response.json()["items"]
    )
