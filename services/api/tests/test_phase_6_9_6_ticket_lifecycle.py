"""Phase 6.9.6: ticket lifecycle, status transitions and timestamps.

Layers:

* unit: the status/priority vocabulary the API accepts,
* HTTP: 422 for unknown values, 409 for a forbidden transition, 200 for
  a legal one, and the no-op contract,
* database: the trigger enforces the same matrix for writers that
  bypass the API, and maintains ``updated_at`` on real changes only,
* concurrency: a queued transition revalidates against the committed
  row instead of the client's stale view.

The matrix is the one in ``docs/architecture.md``. The database trigger
is the only copy; this module asserts the observable behaviour of that
single source of truth.
"""

import uuid
from typing import get_args

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.schemas.tickets import TicketPatchIn, TicketStatus
from tests.conftest import ADMIN_DATABASE_URL, TEST_USERS

CUSTOMER_ID = TEST_USERS["customer"]

STATUSES = (
    "open",
    "in_progress",
    "waiting_customer",
    "escalated",
    "resolved",
    "closed",
)

ALLOWED = {
    "open": {"in_progress"},
    "in_progress": {"waiting_customer", "resolved", "escalated"},
    "waiting_customer": {"open"},
    "escalated": {"open"},
    "resolved": {"closed", "open"},
    "closed": set(),
}

ALLOWED_PAIRS = [
    (old, new) for old, targets in ALLOWED.items() for new in sorted(targets)
]

# Phase 13 Part 4 narrows the HTTP surface: the database trigger still accepts
# the full matrix, but PATCH may not fabricate an escalation or a clarification
# and may not dismiss an escalated ticket without a review decision.
API_REFUSED_PAIRS = {
    ("in_progress", "waiting_customer"),
    ("in_progress", "escalated"),
    ("escalated", "open"),
}
ALLOWED_PAIRS = [pair for pair in ALLOWED_PAIRS if pair not in API_REFUSED_PAIRS]

FORBIDDEN_PAIRS = [
    (old, new)
    for old in STATUSES
    for new in STATUSES
    if old != new and new not in ALLOWED[old]
]


def _connect():
    return psycopg.connect(ADMIN_DATABASE_URL, connect_timeout=10)


def _create_ticket(*, status: str = "open", priority: str = "medium", human_owned: bool = False) -> str:
    with _connect() as conn:
        return str(
            conn.execute(
                "insert into public.tickets "
                "(customer_id, subject, status, priority, assigned_to_type, assigned_admin_id) "
                "values (%s, %s, %s, %s, %s, %s) returning id",
                (CUSTOMER_ID, f"P696 {uuid.uuid4()}", status, priority,
                 "admin" if human_owned else "ai", TEST_USERS["admin"] if human_owned else None),
            ).fetchone()[0]
        )


def _delete_ticket(ticket_id: str) -> None:
    with _connect() as conn:
        # Phase 6.9.8: PATCH writes an audit row; remove it with the probe.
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


# ---------------------------------------------------------------------------
# Unit: the accepted vocabulary
# ---------------------------------------------------------------------------


def test_status_literal_matches_the_database_enum():
    with _connect() as conn:
        labels = [
            row[0]
            for row in conn.execute(
                """
                select e.enumlabel
                from pg_enum e
                join pg_type t on t.oid = e.enumtypid
                join pg_namespace n on n.oid = t.typnamespace
                where n.nspname = 'public' and t.typname = 'ticket_status'
                order by e.enumsortorder
                """
            )
        ]

    assert list(get_args(TicketStatus)) == labels


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "bogus"},
        {"priority": "super-urgent"},
        {"status": "open", "priority": "SUPER-URGENT"},
    ],
)
def test_patch_schema_rejects_unknown_values(payload):
    with pytest.raises(ValidationError):
        TicketPatchIn(**payload)


# ---------------------------------------------------------------------------
# HTTP: legal transitions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("old,new", ALLOWED_PAIRS)
def test_allowed_transition_succeeds_and_moves_updated_at(
    admin_client: TestClient, old, new
):
    ticket_id = _create_ticket(status=old, human_owned=new == "resolved")

    try:
        before = _row(ticket_id)

        response = admin_client.patch(
            f"/tickets/{ticket_id}", json={"status": new}
        )
        assert response.status_code == 200, (old, new, response.text)
        assert response.json()["status"] == new

        after = _row(ticket_id)
        assert after[0] == new
        assert after[2] > before[2], "a real mutation must move updated_at"
    finally:
        _delete_ticket(ticket_id)


def test_admin_reopens_a_resolved_ticket(admin_client: TestClient):
    ticket_id = _create_ticket(status="resolved")

    try:
        response = admin_client.patch(
            f"/tickets/{ticket_id}", json={"status": "open"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "open"
    finally:
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# HTTP: forbidden transitions and unknown values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("old,new", FORBIDDEN_PAIRS)
def test_forbidden_transition_returns_409_and_changes_nothing(
    admin_client: TestClient, old, new
):
    ticket_id = _create_ticket(status=old)

    try:
        before = _row(ticket_id)

        response = admin_client.patch(
            f"/tickets/{ticket_id}", json={"status": new}
        )
        assert response.status_code == 409, (old, new, response.text)
        assert response.json() == {"detail": "Invalid ticket status transition"}
        assert _row(ticket_id) == before
    finally:
        _delete_ticket(ticket_id)


@pytest.mark.parametrize(
    "payload",
    [{"status": "bogus"}, {"priority": "super-urgent"}],
)
def test_unknown_values_return_422_and_change_nothing(
    admin_client: TestClient, payload
):
    ticket_id = _create_ticket()

    try:
        before = _row(ticket_id)
        response = admin_client.patch(f"/tickets/{ticket_id}", json=payload)
        assert response.status_code == 422, response.text
        assert _row(ticket_id) == before
    finally:
        _delete_ticket(ticket_id)


def test_closed_is_terminal_through_the_api(admin_client: TestClient):
    ticket_id = _create_ticket(status="closed")

    try:
        for target in ("open", "in_progress", "resolved"):
            response = admin_client.patch(
                f"/tickets/{ticket_id}", json={"status": target}
            )
            assert response.status_code == 409, target
        assert _row(ticket_id)[0] == "closed"
    finally:
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# HTTP: no-op and mixed-field semantics
# ---------------------------------------------------------------------------


def test_noop_patch_returns_200_without_mutating(admin_client: TestClient):
    ticket_id = _create_ticket(status="open", priority="medium")

    try:
        before = _row(ticket_id)

        response = admin_client.patch(
            f"/tickets/{ticket_id}",
            json={"status": "open", "priority": "medium"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "open"
        assert _row(ticket_id) == before
    finally:
        _delete_ticket(ticket_id)


def test_unchanged_status_alongside_a_priority_change_is_accepted(
    admin_client: TestClient,
):
    ticket_id = _create_ticket(status="open", priority="medium")

    try:
        before = _row(ticket_id)

        response = admin_client.patch(
            f"/tickets/{ticket_id}",
            json={"status": "open", "priority": "urgent"},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "open"
        assert body["priority"] == "urgent"

        after = _row(ticket_id)
        assert after[:2] == ("open", "urgent")
        assert after[2] > before[2]
    finally:
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# Database: enforcement and timestamps without the API
# ---------------------------------------------------------------------------


def test_database_rejects_a_forbidden_transition_directly():
    ticket_id = _create_ticket(status="open")

    try:
        with _connect() as conn:
            with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
                conn.execute(
                    "update public.tickets set status = 'closed' where id = %s",
                    (ticket_id,),
                )
        assert excinfo.value.diag.constraint_name == "tickets_status_transition"
        assert _row(ticket_id)[0] == "open"
    finally:
        _delete_ticket(ticket_id)


def test_database_moves_updated_at_only_on_a_real_change():
    ticket_id = _create_ticket(status="open", priority="medium")

    try:
        before = _row(ticket_id)

        with _connect() as conn:
            conn.execute(
                "update public.tickets set priority = 'high' where id = %s",
                (ticket_id,),
            )
        changed = _row(ticket_id)
        assert changed[1] == "high"
        assert changed[2] > before[2]

        with _connect() as conn:
            conn.execute(
                "update public.tickets set priority = 'high' where id = %s",
                (ticket_id,),
            )
        assert _row(ticket_id) == changed
    finally:
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# Concurrency: the queued writer validates against the committed row
# ---------------------------------------------------------------------------


def test_concurrent_transition_revalidates_against_the_committed_state():
    ticket_id = _create_ticket(status="open")

    conn_a = _connect()
    conn_b = _connect()

    try:
        # A holds the row lock with an in-flight open -> in_progress.
        conn_a.execute(
            "update public.tickets set status = 'in_progress' where id = %s",
            (ticket_id,),
        )

        # B's stale open -> closed waits, then times out rather than
        # validating against A's uncommitted state.
        conn_b.execute("set statement_timeout = '300ms'")
        with pytest.raises(psycopg.errors.QueryCanceled):
            conn_b.execute(
                "update public.tickets set status = 'closed' where id = %s",
                (ticket_id,),
            )
        conn_b.rollback()
        conn_b.execute("set statement_timeout = 0")

        conn_a.commit()

        # Once A commits, B's transition is invalid from in_progress.
        with pytest.raises(psycopg.errors.CheckViolation) as excinfo:
            conn_b.execute(
                "update public.tickets set status = 'closed' where id = %s",
                (ticket_id,),
            )
        assert excinfo.value.diag.constraint_name == "tickets_status_transition"
        conn_b.rollback()

        assert _row(ticket_id)[0] == "in_progress"
    finally:
        conn_a.close()
        conn_b.close()
        _delete_ticket(ticket_id)


# ---------------------------------------------------------------------------
# Creation: assignment and lifecycle are separate concepts
# ---------------------------------------------------------------------------


def test_new_ticket_starts_open_and_ai_assigned(customer_client: TestClient):
    response = customer_client.post(
        "/tickets", json={"subject": "P696 new ticket lifecycle"}
    )
    assert response.status_code == 201, response.text
    body = response.json()

    try:
        assert body["status"] == "open"
        assert body["assigned_to_type"] == "ai"
        assert body["assigned_admin_id"] is None
        assert body["created_at"] <= body["updated_at"]
        assert _row(body["id"])[0] == "open"
    finally:
        _delete_ticket(body["id"])
