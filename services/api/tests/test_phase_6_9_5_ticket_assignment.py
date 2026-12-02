"""Phase 6.9.5: ticket assignment model and automatic AI assignment.

Layers:

* unit: request/response schemas and the repository allow-list,
* HTTP: the real FastAPI app through the restricted ``shoppilot_api``
  role, with real JWT-free dependency overrides used by the existing
  suite,
* database: the real constraints and triggers through the admin DSN,
* concurrency: two sessions proving that assignment and administrator
  role changes cannot both commit against stale state,
* restricted role: the application role can still perform the ticket
  operations it needs.
"""

import asyncio
import os
import uuid
from typing import get_args

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.repositories import tickets as tickets_repository
from app.schemas.tickets import TicketCreateIn, TicketOut, TicketPatchIn
from tests.conftest import ADMIN_DATABASE_URL, TEST_USERS

DATABASE_URL = os.environ["DATABASE_URL"]

CUSTOMER_ID = TEST_USERS["customer"]
ADMIN_ID = TEST_USERS["admin"]
CAROL_ID = TEST_USERS["carol"]

ASSIGNMENT_FIELDS = (
    "assigned_to",
    "assigned_agent_id",
    "assigned_to_type",
    "assigned_admin_id",
)

ASSIGNMENT_VALUES = {
    "assigned_to": ADMIN_ID,
    "assigned_agent_id": ADMIN_ID,
    "assigned_to_type": "admin",
    "assigned_admin_id": ADMIN_ID,
}


def _connect():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=10)


def _delete_ticket(ticket_id: str) -> None:
    with _connect() as conn:
        # Phase 6.9.8: a PATCH writes an audit row; remove it with the probe.
        conn.execute(
            "delete from public.audit_logs where metadata->>'ticket_id' = %s",
            (ticket_id,),
        )
        conn.execute("delete from public.tickets where id = %s", (ticket_id,))


def _subject(prefix: str) -> str:
    return f"{prefix} {uuid.uuid4()}"


# ---------------------------------------------------------------------------
# Unit: schemas and repository
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("char", ["\x00", "\x07", "\x1b", "\x7f"])
def test_create_schema_rejects_control_characters(char):
    with pytest.raises(ValidationError):
        TicketCreateIn(
            subject="Valid ticket subject",
            description=f"before{char}after",
        )


def test_create_schema_keeps_multiline_description_verbatim():
    description = "Línea uno\nLínea dos\tCon tab  😀"

    payload = TicketCreateIn(subject="Valid ticket subject", description=description)

    assert payload.description == description


@pytest.mark.parametrize("field", ASSIGNMENT_FIELDS)
def test_create_schema_rejects_assignment_fields(field):
    with pytest.raises(ValidationError):
        TicketCreateIn(
            subject="Valid ticket subject",
            **{field: ASSIGNMENT_VALUES[field]},
        )


@pytest.mark.parametrize("field", ASSIGNMENT_FIELDS)
def test_patch_schema_rejects_assignment_fields(field):
    with pytest.raises(ValidationError):
        TicketPatchIn(**{field: ASSIGNMENT_VALUES[field]})


def test_ticket_out_exposes_only_the_new_assignment_fields():
    assert set(TicketOut.model_fields) == {
        "id",
        "customer_id",
        "order_id",
        "subject",
        # Added by Phase 6.9.8 (COM-09) and Phase 6.9.6 (COM-04).
        "description",
        "status",
        "priority",
        "assigned_to_type",
        "assigned_admin_id",
        "created_at",
        "updated_at",
    }
    assert get_args(
        TicketOut.model_fields["assigned_to_type"].annotation
    ) == ("ai", "admin")


def test_repository_rejects_assignment_updates():
    async def scenario():
        with pytest.raises(ValueError):
            await tickets_repository.update_ticket(
                None,
                ticket_id=uuid.uuid4(),
                updates={"assigned_to": ADMIN_ID},
            )

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# HTTP: creation, rejection, and ownership
# ---------------------------------------------------------------------------


def test_new_ticket_is_automatically_assigned_to_ai(
    customer_client: TestClient,
):
    subject = _subject("Phase 6.9.5 AI assignment")
    created = customer_client.post("/tickets", json={"subject": subject})
    assert created.status_code == 201, created.text

    body = created.json()
    ticket_id = body["id"]

    try:
        assert body["assigned_to_type"] == "ai"
        assert body["assigned_admin_id"] is None
        assert body["status"] == "open"
        assert "assigned_to" not in body
        assert "assigned_agent_id" not in body

        with _connect() as conn:
            row = conn.execute(
                "select assigned_to_type::text, assigned_admin_id, "
                "status::text from public.tickets where id = %s",
                (ticket_id,),
            ).fetchone()
        assert row == ("ai", None, "open")
    finally:
        _delete_ticket(ticket_id)


@pytest.mark.parametrize("field", ASSIGNMENT_FIELDS)
def test_client_cannot_supply_assignment_on_create(
    customer_client: TestClient, field
):
    subject = _subject(f"Phase 6.9.5 rejected {field}")

    response = customer_client.post(
        "/tickets",
        json={"subject": subject, field: ASSIGNMENT_VALUES[field]},
    )
    assert response.status_code == 422

    with _connect() as conn:
        count = conn.execute(
            "select count(*) from public.tickets where subject = %s",
            (subject,),
        ).fetchone()[0]
    assert count == 0


def test_admin_cannot_supply_assignment_on_patch(admin_client: TestClient):
    subject = _subject("Phase 6.9.5 patch rejection")

    with _connect() as conn:
        ticket_id = str(
            conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, %s) returning id",
                (CUSTOMER_ID, subject),
            ).fetchone()[0]
        )

    try:
        for field in ASSIGNMENT_FIELDS:
            response = admin_client.patch(
                f"/tickets/{ticket_id}",
                json={field: ASSIGNMENT_VALUES[field]},
            )
            assert response.status_code == 422, (field, response.text)

        response = admin_client.patch(
            f"/tickets/{ticket_id}",
            json={
                "assigned_to_type": "admin",
                "assigned_admin_id": ADMIN_ID,
            },
        )
        assert response.status_code == 422

        with _connect() as conn:
            row = conn.execute(
                "select assigned_to_type::text, assigned_admin_id "
                "from public.tickets where id = %s",
                (ticket_id,),
            ).fetchone()
        assert row == ("ai", None)
    finally:
        _delete_ticket(ticket_id)


def test_admin_status_update_keeps_the_ai_assignment(admin_client: TestClient):
    subject = _subject("Phase 6.9.5 status only")

    with _connect() as conn:
        ticket_id = str(
            conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, %s) returning id",
                (CUSTOMER_ID, subject),
            ).fetchone()[0]
        )

    try:
        updated = admin_client.patch(
            f"/tickets/{ticket_id}", json={"status": "in_progress"}
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["status"] == "in_progress"
        assert body["assigned_to_type"] == "ai"
        assert body["assigned_admin_id"] is None
    finally:
        _delete_ticket(ticket_id)


def test_new_ticket_stays_owned_by_its_customer(carol_client: TestClient):
    subject = _subject("Phase 6.9.5 ownership")

    with _connect() as conn:
        ticket_id = str(
            conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, %s) returning id",
                (CUSTOMER_ID, subject),
            ).fetchone()[0]
        )

    try:
        other = carol_client.get(f"/tickets/{ticket_id}")
        assert other.status_code == 404
        assert other.json() == {"detail": "Ticket not found"}
    finally:
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# Database: constraints and triggers
# ---------------------------------------------------------------------------


def test_database_default_assigns_ai():
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            row = conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, 'P695 default probe') "
                "returning assigned_to_type::text, assigned_admin_id, "
                "status::text",
                (CUSTOMER_ID,),
            ).fetchone()
            assert row == ("ai", None, "open")


def test_invalid_assignment_combinations_fail_at_the_database():
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "insert into public.tickets "
                        "(customer_id, subject, assigned_to_type, "
                        "assigned_admin_id) "
                        "values (%s, 'P695 ai with admin', 'ai', %s)",
                        (CUSTOMER_ID, ADMIN_ID),
                    )

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "insert into public.tickets "
                        "(customer_id, subject, assigned_to_type) "
                        "values (%s, 'P695 admin without id', 'admin')",
                        (CUSTOMER_ID,),
                    )


def test_admin_assignee_must_have_the_admin_role():
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "insert into public.tickets "
                        "(customer_id, subject, assigned_to_type, "
                        "assigned_admin_id) "
                        "values (%s, 'P695 customer assignee', 'admin', %s)",
                        (CUSTOMER_ID, CAROL_ID),
                    )

            ticket_id = conn.execute(
                "insert into public.tickets "
                "(customer_id, subject, assigned_to_type, assigned_admin_id) "
                "values (%s, 'P695 admin assignee', 'admin', %s) "
                "returning id",
                (CUSTOMER_ID, ADMIN_ID),
            ).fetchone()[0]

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "update public.tickets set assigned_admin_id = %s "
                        "where id = %s",
                        (CAROL_ID, ticket_id),
                    )

            assert conn.execute(
                "select assigned_to_type::text, assigned_admin_id "
                "from public.tickets where id = %s",
                (ticket_id,),
            ).fetchone() == ("admin", uuid.UUID(ADMIN_ID))


def test_admin_assignment_restricts_profile_deletion():
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            conn.execute(
                "insert into public.tickets "
                "(customer_id, subject, assigned_to_type, assigned_admin_id) "
                "values (%s, 'P695 restrict probe', 'admin', %s)",
                (CUSTOMER_ID, ADMIN_ID),
            )

            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                conn.execute(
                    "delete from public.profiles where id = %s", (ADMIN_ID,)
                )


def test_assigned_administrator_cannot_be_demoted():
    with _connect() as conn:
        with conn.transaction(force_rollback=True):
            ticket_id = conn.execute(
                "insert into public.tickets "
                "(customer_id, subject, assigned_to_type, assigned_admin_id) "
                "values (%s, 'P695 demotion probe', 'admin', %s) "
                "returning id",
                (CUSTOMER_ID, ADMIN_ID),
            ).fetchone()[0]

            with pytest.raises(psycopg.errors.CheckViolation):
                with conn.transaction():
                    conn.execute(
                        "update public.profiles set role = 'customer' "
                        "where id = %s",
                        (ADMIN_ID,),
                    )

            assert conn.execute(
                "select role::text from public.profiles where id = %s",
                (ADMIN_ID,),
            ).fetchone()[0] == "admin"

            # Reassignment is the required precondition.
            conn.execute(
                "update public.tickets set assigned_to_type = 'ai', "
                "assigned_admin_id = null where id = %s",
                (ticket_id,),
            )
            conn.execute(
                "update public.profiles set role = 'customer' where id = %s",
                (ADMIN_ID,),
            )


# ---------------------------------------------------------------------------
# Concurrency: assignment vs administrator role change
# ---------------------------------------------------------------------------


def _create_temp_user(conn, *, role: str = "customer") -> uuid.UUID:
    user_id = uuid.uuid4()
    conn.execute(
        "insert into auth.users (id, email, raw_user_meta_data) "
        "values (%s, %s, '{}'::jsonb)",
        (user_id, f"p695_conc_{user_id}@local.test"),
    )
    if role != "customer":
        conn.execute(
            "update public.profiles set role = %s where id = %s",
            (role, user_id),
        )
    return user_id


def _cleanup_temp_users(user_ids: list[uuid.UUID]) -> None:
    with _connect() as conn:
        conn.execute(
            "delete from public.tickets where customer_id = any(%s)",
            (user_ids,),
        )
        conn.execute(
            "delete from auth.users where id = any(%s)", (user_ids,)
        )


def test_concurrent_assignment_then_demotion_is_rejected():
    with _connect() as setup:
        admin_id = _create_temp_user(setup, role="admin")
        customer_id = _create_temp_user(setup)

    conn_a = _connect()
    conn_b = _connect()

    try:
        # A holds the assignment lock.
        ticket_id = conn_a.execute(
            "insert into public.tickets "
            "(customer_id, subject, assigned_to_type, assigned_admin_id) "
            "values (%s, 'P695 concurrent assignment', 'admin', %s) "
            "returning id",
            (customer_id, admin_id),
        ).fetchone()[0]

        # B's demotion waits, then times out instead of proceeding on
        # stale state.
        conn_b.execute("set statement_timeout = '300ms'")
        with pytest.raises(psycopg.errors.QueryCanceled):
            conn_b.execute(
                "update public.profiles set role = 'customer' where id = %s",
                (admin_id,),
            )
        conn_b.rollback()
        conn_b.execute("set statement_timeout = 0")

        conn_a.commit()

        # Now that the assignment is committed, the demotion must fail.
        with pytest.raises(psycopg.errors.CheckViolation):
            conn_b.execute(
                "update public.profiles set role = 'customer' where id = %s",
                (admin_id,),
            )
        conn_b.rollback()

        with _connect() as conn:
            assert conn.execute(
                "select assigned_admin_id from public.tickets where id = %s",
                (ticket_id,),
            ).fetchone()[0] == admin_id
    finally:
        conn_a.close()
        conn_b.close()
        _cleanup_temp_users([admin_id, customer_id])


def test_concurrent_demotion_then_assignment_is_rejected():
    with _connect() as setup:
        admin_id = _create_temp_user(setup, role="admin")
        customer_id = _create_temp_user(setup)

    conn_a = _connect()
    conn_b = _connect()

    try:
        # A demotes an unassigned admin and holds the lock.
        conn_a.execute(
            "update public.profiles set role = 'customer' where id = %s",
            (admin_id,),
        )

        # B's assignment waits, then times out instead of assigning to a
        # profile whose demotion is in flight.
        conn_b.execute("set statement_timeout = '300ms'")
        with pytest.raises(psycopg.errors.QueryCanceled):
            conn_b.execute(
                "insert into public.tickets "
                "(customer_id, subject, assigned_to_type, assigned_admin_id) "
                "values (%s, 'P695 concurrent demotion', 'admin', %s)",
                (customer_id, admin_id),
            )
        conn_b.rollback()
        conn_b.execute("set statement_timeout = 0")

        conn_a.commit()

        # The demotion is now committed, so the assignment must fail.
        with pytest.raises(psycopg.errors.CheckViolation):
            conn_b.execute(
                "insert into public.tickets "
                "(customer_id, subject, assigned_to_type, assigned_admin_id) "
                "values (%s, 'P695 concurrent demotion retry', 'admin', %s)",
                (customer_id, admin_id),
            )
        conn_b.rollback()
    finally:
        conn_a.close()
        conn_b.close()
        _cleanup_temp_users([admin_id, customer_id])


# ---------------------------------------------------------------------------
# Restricted application role
# ---------------------------------------------------------------------------


def test_restricted_role_can_use_the_assignment_model():
    with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
        with conn.transaction(force_rollback=True):
            ticket_id = conn.execute(
                "insert into public.tickets (customer_id, subject) "
                "values (%s, 'P695 role probe') "
                "returning id, assigned_to_type::text, assigned_admin_id",
                (CUSTOMER_ID,),
            ).fetchone()
            assert ticket_id[1:] == ("ai", None)

            # Phase 6.9.6: open -> in_progress is legal; open -> closed is not.
            conn.execute(
                "update public.tickets set status = 'in_progress' where id = %s",
                (ticket_id[0],),
            )

            assigned = conn.execute(
                "insert into public.tickets "
                "(customer_id, subject, assigned_to_type, assigned_admin_id) "
                "values (%s, 'P695 role admin probe', 'admin', %s) "
                "returning assigned_to_type::text, assigned_admin_id",
                (CUSTOMER_ID, ADMIN_ID),
            ).fetchone()
            assert assigned == ("admin", uuid.UUID(ADMIN_ID))

    with psycopg.connect(DATABASE_URL, connect_timeout=10) as conn:
        with pytest.raises(psycopg.errors.UndefinedColumn):
            conn.execute("select assigned_to from public.tickets limit 1")
