"""Phase 6.9.7: ticket message persistence and read authorization.

Layers:

* database: sender/visibility constraints, cascade and set-null,
* RLS: the policy is exercised with temporary grants inside a
  transaction that is always rolled back, separately from the PostgREST
  privilege-denial tests in ``test_security_postgrest.py``,
* HTTP: ownership, admin-only internal messages, filtered pagination
  totals and deterministic ordering,
* privileges: the backend role can read but never write messages.

No message writer exists in Phase 6.9, so every write below runs as the
migration role inside a rolled-back transaction.
"""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient

from tests.conftest import ADMIN_DATABASE_URL, TEST_USERS

CUSTOMER_ID = TEST_USERS["customer"]
OTHER_CUSTOMER_ID = TEST_USERS["carol"]
ADMIN_ID = TEST_USERS["admin"]

DATABASE_URL = os.environ["DATABASE_URL"]


def _connect():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=10)


def _create_ticket(customer_id: str = CUSTOMER_ID) -> str:
    with _connect() as conn:
        return str(
            conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, %s) returning id",
                (customer_id, f"P697 {uuid.uuid4()}"),
            ).fetchone()[0]
        )


def _delete_ticket(ticket_id: str) -> None:
    with _connect() as conn:
        conn.execute("delete from public.tickets where id = %s", (ticket_id,))


def _add_message(
    ticket_id: str,
    *,
    sender_type: str = "customer",
    sender_id: str | None = CUSTOMER_ID,
    content: str = "message",
    is_internal: bool = False,
    created_at: datetime | None = None,
) -> str:
    with _connect() as conn:
        return str(
            conn.execute(
                "insert into public.ticket_messages "
                "(ticket_id, sender_type, sender_id, content, is_internal, "
                "created_at) "
                "values (%s, %s, %s, %s, %s, coalesce(%s, now())) "
                "returning id",
                (
                    ticket_id,
                    sender_type,
                    sender_id,
                    content,
                    is_internal,
                    created_at,
                ),
            ).fetchone()[0]
        )


# ---------------------------------------------------------------------------
# Database: constraints and referential actions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", ["", "   "])
def test_empty_or_space_only_content_is_rejected(content):
    ticket_id = _create_ticket()

    try:
        with _connect() as conn:
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "insert into public.ticket_messages "
                    "(ticket_id, sender_type, sender_id, content) "
                    "values (%s, 'customer', %s, %s)",
                    (ticket_id, CUSTOMER_ID, content),
                )
    finally:
        _delete_ticket(ticket_id)


def test_ai_message_cannot_carry_a_profile_id():
    ticket_id = _create_ticket()

    try:
        with _connect() as conn:
            with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
                conn.execute(
                    "insert into public.ticket_messages "
                    "(ticket_id, sender_type, sender_id, content) "
                    "values (%s, 'ai', %s, 'ai with profile')",
                    (ticket_id, CUSTOMER_ID),
                )
        assert (
            excinfo.value.diag.constraint_name
            == "ticket_messages_ai_sender_has_no_profile"
        )
    finally:
        _delete_ticket(ticket_id)


def test_customer_message_cannot_be_internal():
    ticket_id = _create_ticket()

    try:
        with _connect() as conn:
            with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
                conn.execute(
                    "insert into public.ticket_messages "
                    "(ticket_id, sender_type, sender_id, content, is_internal) "
                    "values (%s, 'customer', %s, 'hidden customer note', true)",
                    (ticket_id, CUSTOMER_ID),
                )
        assert (
            excinfo.value.diag.constraint_name
            == "ticket_messages_customer_message_is_visible"
        )
    finally:
        _delete_ticket(ticket_id)


def test_admin_internal_message_is_accepted():
    ticket_id = _create_ticket()

    try:
        with _connect() as conn:
            row = conn.execute(
                "insert into public.ticket_messages "
                "(ticket_id, sender_type, sender_id, content, is_internal) "
                "values (%s, 'admin', %s, 'internal note', true) "
                "returning is_internal",
                (ticket_id, ADMIN_ID),
            ).fetchone()
        assert row == (True,)
    finally:
        _delete_ticket(ticket_id)


def test_deleting_a_ticket_deletes_its_messages():
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            ticket_id = conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, 'P697 cascade') returning id",
                (CUSTOMER_ID,),
            ).fetchone()[0]
            conn.execute(
                "insert into public.ticket_messages "
                "(ticket_id, sender_type, sender_id, content) "
                "values (%s, 'customer', %s, 'will cascade')",
                (ticket_id, CUSTOMER_ID),
            )

            conn.execute("delete from public.tickets where id = %s", (ticket_id,))
            assert conn.execute(
                "select count(*) from public.ticket_messages "
                "where ticket_id = %s",
                (ticket_id,),
            ).fetchone()[0] == 0


def test_deleting_a_profile_keeps_the_message_without_attribution():
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            sender_id = uuid.uuid4()
            conn.execute(
                "insert into auth.users (id, email, raw_user_meta_data) "
                "values (%s, %s, '{}'::jsonb)",
                (sender_id, f"p697_{sender_id}@local.test"),
            )
            ticket_id = conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, 'P697 set null') returning id",
                (CUSTOMER_ID,),
            ).fetchone()[0]
            conn.execute(
                "insert into public.ticket_messages "
                "(ticket_id, sender_type, sender_id, content) "
                "values (%s, 'customer', %s, 'attributed then deleted')",
                (ticket_id, sender_id),
            )

            conn.execute(
                "delete from public.profiles where id = %s", (sender_id,)
            )
            assert conn.execute(
                "select sender_id from public.ticket_messages "
                "where ticket_id = %s",
                (ticket_id,),
            ).fetchone()[0] is None


# ---------------------------------------------------------------------------
# RLS policy with temporary grants (rolled back)
# ---------------------------------------------------------------------------


def _rls_visible_message_ids(ticket_id: str) -> dict[str, list[str]]:
    """Read the ticket's messages as each identity under the RLS policy."""

    identities = {
        "owner": CUSTOMER_ID,
        "other_customer": OTHER_CUSTOMER_ID,
        "admin": ADMIN_ID,
    }
    visible: dict[str, list[str]] = {}

    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            # Temporary client grants: normally authenticated holds no
            # table privilege at all.
            conn.execute(
                "grant select on public.ticket_messages to authenticated"
            )
            conn.execute("grant select on public.tickets to authenticated")

            for name, user_id in identities.items():
                conn.execute("reset role")
                conn.execute("set local role authenticated")
                conn.execute(
                    "select set_config('request.jwt.claims', %s, true)",
                    (json.dumps({"sub": str(user_id), "role": "authenticated"}),),
                )
                visible[name] = [
                    str(row[0])
                    for row in conn.execute(
                        "select id from public.ticket_messages "
                        "where ticket_id = %s order by id",
                        (ticket_id,),
                    )
                ]

    return visible


def test_rls_policy_scopes_messages_to_the_owner_and_hides_internal():
    ticket_id = _create_ticket()

    try:
        visible_customer = _add_message(ticket_id, content="customer says")
        internal_admin = _add_message(
            ticket_id,
            sender_type="admin",
            sender_id=ADMIN_ID,
            content="admin internal",
            is_internal=True,
        )
        visible_admin = _add_message(
            ticket_id,
            sender_type="admin",
            sender_id=ADMIN_ID,
            content="admin reply",
        )
        ai_message = _add_message(
            ticket_id, sender_type="ai", sender_id=None, content="ai reply"
        )

        visible = _rls_visible_message_ids(ticket_id)

        assert set(visible["owner"]) == {
            visible_customer,
            visible_admin,
            ai_message,
        }
        assert internal_admin not in visible["owner"]
        assert visible["other_customer"] == []
        assert set(visible["admin"]) == {
            visible_customer,
            internal_admin,
            visible_admin,
            ai_message,
        }
    finally:
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# Privileges: read-only backend
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "insert into public.ticket_messages "
        "(ticket_id, sender_type, content) "
        "select id, 'ai', 'probe' from public.tickets limit 1",
        "update public.ticket_messages set content = 'probe'",
        "delete from public.ticket_messages",
    ],
)
def test_backend_role_cannot_write_messages(sql):
    with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)


# ---------------------------------------------------------------------------
# HTTP: ownership, visibility and pagination
# ---------------------------------------------------------------------------


def _seed_conversation(ticket_id: str) -> dict[str, str]:
    return {
        "visible_1": _add_message(ticket_id, content="first visible"),
        "internal_1": _add_message(
            ticket_id,
            sender_type="admin",
            sender_id=ADMIN_ID,
            content="first internal",
            is_internal=True,
        ),
        "visible_2": _add_message(
            ticket_id, sender_type="ai", sender_id=None, content="second visible"
        ),
        "visible_3": _add_message(
            ticket_id,
            sender_type="admin",
            sender_id=ADMIN_ID,
            content="third visible",
        ),
        "internal_2": _add_message(
            ticket_id,
            sender_type="admin",
            sender_id=ADMIN_ID,
            content="second internal",
            is_internal=True,
        ),
    }


def test_owner_sees_visible_messages_with_a_matching_total(
    customer_client: TestClient,
):
    ticket_id = _create_ticket()

    try:
        ids = _seed_conversation(ticket_id)

        response = customer_client.get(f"/tickets/{ticket_id}/messages")
        assert response.status_code == 200, response.text
        body = response.json()

        returned = {item["id"] for item in body["items"]}
        assert returned == {ids["visible_1"], ids["visible_2"], ids["visible_3"]}
        assert body["total"] == len(body["items"]) == 3
        assert all(item["is_internal"] is False for item in body["items"])
        assert body["limit"] == 20
        assert body["offset"] == 0
        scoped = customer_client.get(
            f"/tickets/{ticket_id}/messages",
            params={"customer_view": "true", "limit": 1, "offset": 1},
        )
        assert scoped.status_code == 200
        assert scoped.json()["total"] == 3
        assert [item["id"] for item in scoped.json()["items"]] == [ids["visible_2"]]
    finally:
        _delete_ticket(ticket_id)


def test_admin_sees_internal_and_visible_messages(admin_client: TestClient):
    ticket_id = _create_ticket()

    try:
        ids = _seed_conversation(ticket_id)

        response = admin_client.get(f"/tickets/{ticket_id}/messages")
        assert response.status_code == 200, response.text
        body = response.json()

        assert {item["id"] for item in body["items"]} == set(ids.values())
        assert body["total"] == 5
    finally:
        _delete_ticket(ticket_id)


def test_other_customer_cannot_read_messages(carol_client: TestClient):
    ticket_id = _create_ticket()

    try:
        _add_message(ticket_id, content="private conversation")

        response = carol_client.get(f"/tickets/{ticket_id}/messages")
        assert response.status_code == 404
        assert response.json() == {"detail": "Ticket not found"}
    finally:
        _delete_ticket(ticket_id)


def test_unknown_profile_cannot_read_messages(unknown_user_client: TestClient):
    ticket_id = _create_ticket()

    try:
        response = unknown_user_client.get(f"/tickets/{ticket_id}/messages")
        assert response.status_code == 403
    finally:
        _delete_ticket(ticket_id)


def test_pagination_is_applied_to_the_filtered_set(customer_client: TestClient):
    ticket_id = _create_ticket()

    try:
        _seed_conversation(ticket_id)

        first = customer_client.get(
            f"/tickets/{ticket_id}/messages", params={"limit": 2, "offset": 0}
        )
        second = customer_client.get(
            f"/tickets/{ticket_id}/messages", params={"limit": 2, "offset": 2}
        )

        assert first.status_code == second.status_code == 200
        assert first.json()["total"] == second.json()["total"] == 3
        assert len(first.json()["items"]) == 2
        assert len(second.json()["items"]) == 1

        combined = [
            item["id"]
            for item in first.json()["items"] + second.json()["items"]
        ]
        assert len(combined) == len(set(combined)) == 3
    finally:
        _delete_ticket(ticket_id)


def test_empty_ticket_returns_an_empty_page(customer_client: TestClient):
    ticket_id = _create_ticket()

    try:
        response = customer_client.get(f"/tickets/{ticket_id}/messages")
        assert response.status_code == 200
        assert response.json() == {
            "items": [],
            "total": 0,
            "limit": 20,
            "offset": 0,
        }
    finally:
        _delete_ticket(ticket_id)


def test_ordering_is_deterministic_by_created_at_then_id(
    customer_client: TestClient,
):
    ticket_id = _create_ticket()
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)

    try:
        late = _add_message(
            ticket_id, content="late", created_at=base + timedelta(minutes=2)
        )
        tie_a = _add_message(ticket_id, content="tie a", created_at=base)
        tie_b = _add_message(ticket_id, content="tie b", created_at=base)
        early = _add_message(
            ticket_id, content="early", created_at=base - timedelta(minutes=1)
        )

        expected = [early] + sorted([tie_a, tie_b]) + [late]

        response = customer_client.get(f"/tickets/{ticket_id}/messages")
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["items"]] == expected
    finally:
        _delete_ticket(ticket_id)


def test_open_ticket_cannot_receive_a_customer_message(customer_client: TestClient):
    ticket_id = _create_ticket()

    try:
        url = f"/tickets/{ticket_id}/messages"
        payload = {"content": "probe", "client_message_id": str(uuid.uuid4()),
                   "in_reply_to_message_id": str(uuid.uuid4())}
        assert customer_client.post(url,json=payload).status_code == 409
        assert customer_client.post(url,json=payload | {"is_internal": True}).status_code == 422
        assert customer_client.get(url).json()["items"] == []
    finally:
        _delete_ticket(ticket_id)
