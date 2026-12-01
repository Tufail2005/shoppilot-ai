"""Phase 13 Part 4 human-handoff regressions.

Every rule under test lives in SQL; these tests assert the observable
contract at the API, the SQL boundary and the real PostgreSQL state.
"""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.auth import get_current_user
from app.main import app
from tests.conftest import API_DATABASE_URL, TEST_USERS, _override_get_current_user
from tests.security_support import create_user, delete_user
from tests.test_phase_12_queue import queue_db
from tests.test_phase_13_escalation_review import (  # noqa: F401 - fixtures
    ADMIN_ID,
    CUSTOMER_ID,
    Fixtures,
    admin_db,
)


@contextmanager
def as_user(user_id, client):
    """Temporarily authenticate the shared test client as another user."""

    previous = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_user] = _override_get_current_user(str(user_id))
    try:
        yield client
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous


class HandoffFixtures(Fixtures):
    def customer_message(self, ticket_id, content="Where is my order?"):
        message = self.conn.execute(
            "insert into public.ticket_messages(ticket_id,sender_type,sender_id,content) "
            "values (%s,'customer',%s,%s) returning id",
            (ticket_id, CUSTOMER_ID, content),
        ).fetchone()[0]
        self.created["ticket_messages"].append(message)
        return message

    def admin_message(self, ticket_id, content="Please confirm the details.", *,
                      internal=False, admin_id=ADMIN_ID):
        message = self.conn.execute(
            "insert into public.ticket_messages(ticket_id,sender_type,sender_id,"
            "is_internal,content) values (%s,'admin',%s,%s,%s) returning id",
            (ticket_id, admin_id, internal, content),
        ).fetchone()[0]
        self.created["ticket_messages"].append(message)
        return message

    def assigned_ticket(self, *, status="open", order_id=None, admin_id=ADMIN_ID):
        ticket = self.conn.execute(
            "insert into public.tickets(customer_id,order_id,subject,status,"
            "assigned_to_type,assigned_admin_id) "
            "values (%s,%s,'Phase 13 handoff fixture',%s,'admin',%s) returning id",
            (CUSTOMER_ID, order_id, status, admin_id),
        ).fetchone()[0]
        self.created["tickets"].append(ticket)
        return ticket

    def approved_refund(self, ticket_id, job_id, order_id, amount="50.00"):
        decision = self.refund(ticket_id, job_id, order_id, amount)
        self.conn.execute(
            "update shoppilot_ticket.refund_decisions set disposition='internally_approved',"
            "reason='within_limit',reserved_amount=calculated_amount where id=%s",
            (decision,),
        )
        return decision

    def cleanup(self):
        db = self.conn
        tickets = self.created["tickets"]
        if tickets:
            # Every audit this suite creates names its ticket in metadata; the
            # ticket row itself goes away in the shared cleanup.
            db.execute(
                "delete from public.audit_logs where metadata->>'ticket_id' = any(%s)",
                ([str(ticket) for ticket in tickets],),
            )
            db.execute(
                "delete from shoppilot_ticket.ticket_operations where ticket_id = any(%s)",
                (tickets,),
            )
            db.execute(
                "update public.tickets set human_clarification_id = null where id = any(%s)",
                (tickets,),
            )
            db.execute(
                "delete from shoppilot_ticket.escalation_decisions where ticket_id = any(%s)",
                (tickets,),
            )
            db.execute(
                "delete from public.escalations where ticket_id = any(%s)", (tickets,),
            )
            db.execute(
                "delete from shoppilot_ticket.refund_decisions where ticket_id = any(%s)",
                (tickets,),
            )
            # Children first: receipts, escalations and refund decisions all
            # point at messages and jobs. Messages and jobs reference each
            # other, so drop the references before either deletion.
            db.execute(
                "update public.ticket_messages set ai_job_id=null, clarification_kind=null,"
                " in_reply_to_message_id=null, client_message_id=null, reply_digest=null"
                " where ticket_id = any(%s)", (tickets,),
            )
            db.execute(
                "delete from shoppilot_ticket.jobs where ticket_id = any(%s)", (tickets,),
            )
            db.execute(
                "delete from public.ticket_messages where ticket_id = any(%s)", (tickets,),
            )
        super().cleanup()


@pytest.fixture
def handoff(admin_db):
    partition = HandoffFixtures(admin_db)
    try:
        yield partition
    finally:
        partition.cleanup()


def _state(client, ticket):
    response = client.get(f"/admin/tickets/{ticket}/handoff-state")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def _marker(client, ticket):
    return _state(client, ticket)["expected_state"]


def _takeover(client, ticket, **extra):
    return client.post(
        f"/admin/tickets/{ticket}/takeover",
        json={"expected_state": _marker(client, ticket),
              "client_request_id": str(uuid4()), **extra},
    )


def _message(client, ticket, **extra):
    payload = {"expected_state": _marker(client, ticket),
               "client_request_id": str(uuid4()), "visibility": "customer",
               "content": "Could you confirm the delivery address?", "request_reply": False}
    payload.update(extra)
    return client.post(f"/admin/tickets/{ticket}/messages", json=payload)


def _return(client, ticket, input_message_id, **extra):
    payload = {"expected_state": _marker(client, ticket),
               "client_request_id": str(uuid4()), "reason_code": "handoff_complete",
               "input_message_id": str(input_message_id)}
    payload.update(extra)
    return client.post(f"/admin/tickets/{ticket}/return-to-ai", json=payload)


def _customer_reply(client, ticket, clarification, *, content="Here are the details.",
                    order_id=None, confirm=False):
    return client.post(
        f"/tickets/{ticket}/messages",
        json={"client_message_id": str(uuid4()),
              "in_reply_to_message_id": str(clarification),
              "content": content, "order_id": order_id,
              "confirm_whole_refund": confirm},
    )


# ---------------------------------------------------------------------------
# Route surface and authorization
# ---------------------------------------------------------------------------


def test_only_supported_handoff_routes_exist():
    paths = {
        path: sorted(method.upper() for method in operations)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/admin/tickets")
    }
    assert paths == {
        "/admin/tickets/{ticket_id}/handoff-state": ["GET"],
        "/admin/tickets/{ticket_id}/takeover": ["POST"],
        "/admin/tickets/{ticket_id}/messages": ["POST"],
        "/admin/tickets/{ticket_id}/return-to-ai": ["POST"],
    }


def test_handoff_state_requires_an_administrator(client, handoff):
    ticket = handoff.ticket()
    assert client.get(f"/admin/tickets/{ticket}/handoff-state").status_code == 401
    with as_user(CUSTOMER_ID, client) as customer:
        assert customer.get(f"/admin/tickets/{ticket}/handoff-state").status_code == 403
        assert customer.post(
            f"/admin/tickets/{ticket}/takeover",
            json={"expected_state": "0" * 64, "client_request_id": str(uuid4())},
        ).status_code == 403


def test_handoff_state_is_typed_and_sanitized(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order)
    job = handoff.job(ticket)
    handoff.escalation(ticket, job)
    body = _state(admin_client, ticket)
    assert set(body) == {
        "ticket_id", "status", "priority", "assignment", "expected_state",
        "processing", "review", "resolution", "reply", "takeover", "return_to_ai",
    }
    assert body["assignment"] == {"type": "ai", "admin_id": None}
    assert body["review"]["pending"] is True
    assert body["return_to_ai"]["work_scope"] == "nonfinancial"
    assert body["resolution"] == {"allowed": False, "blocked_reason": "review_pending"}
    assert "proposed_action" not in str(body) and "claim_token" not in str(body)


def test_escalated_status_alone_is_not_a_pending_review(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order)
    job = handoff.job(ticket)
    escalation = handoff.escalation(ticket, job, status="rejected")
    body = _state(admin_client, ticket)
    assert body["status"] == "escalated"
    assert body["review"]["pending"] is False
    assert body["review"]["pending_count"] == 0
    assert body["review"]["latest_decision"] is None
    assert handoff.db.execute(
        "select status from public.escalations where id=%s", (escalation,),
    ).fetchone() == ("rejected",)


def test_expected_state_binds_generations_input_and_review(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order)
    job = handoff.job(ticket)
    first = _marker(admin_client, ticket)
    handoff.escalation(ticket, job)
    assert _marker(admin_client, ticket) != first
    second = _marker(admin_client, ticket)
    handoff.customer_message(ticket)
    assert _marker(admin_client, ticket) != second


# ---------------------------------------------------------------------------
# Takeover
# ---------------------------------------------------------------------------


def test_takeover_cancels_active_ai_work_and_records_the_receipt(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    job = handoff.job(ticket, status="queued")
    before = _state(admin_client, ticket)
    assert before["processing"]["state"] == "queued"

    response = _takeover(admin_client, ticket, reason="Take over from AI")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "in_progress"
    assert body["assignment"] == {"type": "admin", "admin_id": str(ADMIN_ID)}
    assert body["invalidated_job"] == {"id": str(job), "status": "cancelled"}
    assert body["previous_status"] == "open" and body["previous_assignment"] == "ai"
    assert body["replayed"] is False

    assert handoff.db.execute(
        "select status, failure_code from shoppilot_ticket.jobs where id=%s", (job,),
    ).fetchone() == ("cancelled", "ticket_changed")
    assert handoff.db.execute(
        "select assigned_to_type, assigned_admin_id, status from public.tickets where id=%s",
        (ticket,),
    ).fetchone() == ("admin", uuid.UUID(ADMIN_ID), "in_progress")
    receipt = handoff.db.execute(
        "select operation, actor_role, expected_state, message_id, job_id "
        "from shoppilot_ticket.ticket_operations where ticket_id=%s", (ticket,),
    ).fetchone()
    assert receipt[0] == "takeover" and receipt[1] == "admin"
    assert receipt[2] == before["expected_state"] and receipt[3] is None and receipt[4] is None
    assert handoff.db.execute(
        "select count(*) from public.audit_logs where action='ticket.taken_over' "
        "and metadata->>'ticket_id'=%s", (str(ticket),),
    ).fetchone() == (1,)


def test_takeover_refuses_a_still_valid_pending_proposal(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order)
    job = handoff.job(ticket)
    escalation = handoff.escalation(ticket, job)
    response = _takeover(admin_client, ticket)
    assert response.status_code == 409 and "decided" in response.text
    assert handoff.db.execute(
        "select status from public.escalations where id=%s", (escalation,),
    ).fetchone() == ("pending",)
    assert handoff.db.execute(
        "select assigned_to_type, status from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("ai", "escalated")
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.ticket_operations where ticket_id=%s", (ticket,),
    ).fetchone() == (0,)


def test_takeover_supersedes_only_structurally_stale_proposals(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order)
    job = handoff.job(ticket, generation=1)
    escalation = handoff.escalation(ticket, job)
    handoff.job(ticket, generation=2, status="cancelled")

    response = _takeover(admin_client, ticket)
    assert response.status_code == 200, response.text
    assert response.json()["superseded_escalation_ids"] == [str(escalation)]
    assert handoff.db.execute(
        "select status from public.escalations where id=%s", (escalation,),
    ).fetchone() == ("superseded",)


def test_takeover_from_waiting_customer_returns_to_processing(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="waiting_customer")
    handoff.job(ticket, status="succeeded", outcome="waiting_customer")
    response = _takeover(admin_client, ticket)
    assert response.status_code == 200, response.text
    assert response.json()["previous_status"] == "waiting_customer"
    assert handoff.db.execute(
        "select status, human_clarification_id from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("in_progress", None)


def test_takeover_refuses_ineligible_and_own_ownership(admin_client, handoff):
    resolved = handoff.ticket(status="resolved")
    assert _takeover(admin_client, resolved).status_code == 409

    owned = handoff.assigned_ticket(status="in_progress")
    response = _takeover(admin_client, owned)
    assert response.status_code == 409 and "already" in response.text
    assert handoff.db.execute(
        "select assigned_to_type, assigned_admin_id from public.tickets where id=%s",
        (owned,),
    ).fetchone() == ("admin", uuid.UUID(ADMIN_ID))


def test_takeover_is_idempotent_and_conflicts_on_a_different_request(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    marker = _marker(admin_client, ticket)
    request_id = str(uuid4())
    payload = {"expected_state": marker, "client_request_id": request_id,
               "reason": "Take over from AI"}
    first = admin_client.post(f"/admin/tickets/{ticket}/takeover", json=payload)
    assert first.status_code == 200, first.text
    replay = admin_client.post(f"/admin/tickets/{ticket}/takeover", json=payload)
    assert replay.status_code == 200
    assert replay.json() | {"replayed": False} == first.json()
    conflict = admin_client.post(
        f"/admin/tickets/{ticket}/takeover",
        json={**payload, "reason": "A different reason"},
    )
    assert conflict.status_code == 409
    other = handoff.ticket(order_id=order, status="open")
    assert admin_client.post(
        f"/admin/tickets/{other}/takeover",
        json={**payload, "expected_state": _marker(admin_client, other)},
    ).status_code == 409
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.ticket_operations where ticket_id=%s",
        (ticket,),
    ).fetchone() == (1,)


def test_takeover_rejects_a_stale_marker(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    stale = _marker(admin_client, ticket)
    handoff.job(ticket, status="cancelled")
    response = admin_client.post(
        f"/admin/tickets/{ticket}/takeover",
        json={"expected_state": stale, "client_request_id": str(uuid4())},
    )
    assert response.status_code == 409
    assert handoff.db.execute(
        "select assigned_to_type from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("ai",)


def test_second_administrator_cannot_take_over_or_mutate(client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    other_admin = create_user(role="admin")
    try:
        with as_user(other_admin.id, client) as other:
            state = _state(other, ticket)
            assert state["assignment"]["admin_id"] == str(ADMIN_ID)
            assert state["takeover"] == {"eligible": False, "reason": "owned_by_other"}
            assert state["reply"]["can_message"] is False
            assert _message(other, ticket).status_code == 409
            assert other.post(
                f"/admin/tickets/{ticket}/takeover",
                json={"expected_state": state["expected_state"],
                      "client_request_id": str(uuid4())},
            ).status_code == 409
    finally:
        delete_user(other_admin)


def test_takeover_waits_for_the_assignment_advisory_lock(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    with psycopg.connect(os.environ["TEST_ADMIN_DATABASE_URL"]) as holder:
        holder.execute("select pg_advisory_lock(695,hashtext(%s))", (str(ADMIN_ID),))
        try:
            blocked = _takeover(admin_client, ticket)
        finally:
            holder.execute("select pg_advisory_unlock(695,hashtext(%s))", (str(ADMIN_ID),))
    assert blocked.status_code == 503
    assert handoff.db.execute(
        "select assigned_to_type from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("ai",)
    assert _takeover(admin_client, ticket).status_code == 200


def test_demoting_the_assigned_administrator_is_refused(handoff):
    handoff.assigned_ticket(status="in_progress")
    with pytest.raises(psycopg.errors.CheckViolation):
        handoff.db.execute(
            "update public.profiles set role='customer' where id=%s", (ADMIN_ID,),
        )


# ---------------------------------------------------------------------------
# Administrator messages, internal notes and clarification binding
# ---------------------------------------------------------------------------


def test_customer_visible_message_can_request_a_bound_reply(client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    with as_user(ADMIN_ID, client) as admin:
        response = _message(admin, ticket, request_reply=True)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "waiting_customer"
    assert body["message"]["sender_type"] == "admin"
    assert body["message"]["is_internal"] is False
    clarification = body["clarification_id"]
    assert clarification == body["message"]["id"]
    assert handoff.db.execute(
        "select status, human_clarification_id from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("waiting_customer", uuid.UUID(clarification))
    assert handoff.db.execute(
        "select count(*) from public.audit_logs where action='ticket.admin_replied' "
        "and metadata->>'clarification_id'=%s", (clarification,),
    ).fetchone() == (1,)

    with as_user(CUSTOMER_ID, client) as customer:
        listed = customer.get(f"/tickets/{ticket}/messages")
    assert listed.status_code == 200
    assert any(row["id"] == clarification for row in listed.json()["items"])


def test_internal_note_is_invisible_to_the_customer(client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    with as_user(ADMIN_ID, client) as admin:
        note = _message(admin, ticket, visibility="internal",
                        content="Internal: customer is a chargeback risk.")
        admin_view = admin.get(f"/tickets/{ticket}/messages").json()
    assert note.status_code == 201, note.text
    assert note.json()["message"]["is_internal"] is True
    assert note.json()["status"] == "in_progress"
    assert admin_view["total"] == 1
    assert admin_view["items"][0]["is_internal"] is True

    with as_user(CUSTOMER_ID, client) as customer:
        customer_view = customer.get(f"/tickets/{ticket}/messages").json()
        detail = customer.get(f"/tickets/{ticket}").text
    assert customer_view["total"] == 0 and customer_view["items"] == []
    assert "chargeback" not in detail


def test_admin_message_requires_human_ownership(admin_client, handoff):
    order = handoff.order()
    resolved = handoff.ticket(order_id=order, status="resolved")
    assert _message(admin_client, resolved).status_code == 409

    ai_ticket = handoff.ticket(order_id=order, status="open")
    assert _message(admin_client, ai_ticket).status_code == 409
    assert handoff.db.execute(
        "select count(*) from public.ticket_messages where ticket_id=%s", (ai_ticket,),
    ).fetchone() == (0,)


def test_admin_message_idempotency_is_content_bound(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="open", order_id=order)
    request_id = str(uuid4())
    payload = {"expected_state": _marker(admin_client, ticket),
               "client_request_id": request_id, "visibility": "customer",
               "content": "  We are checking this.  ", "request_reply": False}
    first = admin_client.post(f"/admin/tickets/{ticket}/messages", json=payload)
    assert first.status_code == 201, first.text
    replay = admin_client.post(f"/admin/tickets/{ticket}/messages", json=payload)
    assert replay.status_code == 201
    assert replay.json() | {"replayed": False} == first.json()
    assert first.json()["message"]["content"] == "We are checking this."
    conflict = admin_client.post(
        f"/admin/tickets/{ticket}/messages", json={**payload, "content": "Different"},
    )
    assert conflict.status_code == 409
    assert handoff.db.execute(
        "select count(*) from public.ticket_messages where ticket_id=%s", (ticket,),
    ).fetchone() == (1,)


def test_internal_note_cannot_request_a_reply(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="open", order_id=order)
    response = _message(admin_client, ticket, visibility="internal", request_reply=True)
    assert response.status_code == 422
    assert handoff.db.execute(
        "select status, human_clarification_id from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("open", None)


def test_a_second_clarification_is_refused_while_one_is_pending(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    assert _message(admin_client, ticket, request_reply=True).status_code == 201
    assert _message(admin_client, ticket, request_reply=True, content="Again?").status_code == 409
    # A plain status message is still allowed and does not retarget the question.
    plain = _message(admin_client, ticket, content="Still waiting.")
    assert plain.status_code == 201
    clarification = handoff.db.execute(
        "select human_clarification_id from public.tickets where id=%s", (ticket,),
    ).fetchone()[0]
    assert clarification is not None
    assert clarification != uuid.UUID(plain.json()["message"]["id"])


# ---------------------------------------------------------------------------
# Customer replies under human ownership
# ---------------------------------------------------------------------------


def test_customer_reply_answers_the_bound_clarification_without_an_ai_job(client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    with as_user(ADMIN_ID, client) as admin:
        clarification = _message(admin, ticket, request_reply=True).json()["clarification_id"]
    before = handoff.db.execute(
        "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
    ).fetchone()[0]

    with as_user(CUSTOMER_ID, client) as customer:
        processing = customer.get(f"/tickets/{ticket}/processing").json()
        assert processing == {
            "state": "idle", "clarification_id": None, "reply_kind": None,
            "human_clarification": {"id": clarification, "content": "Could you confirm the delivery address?"},
        }
        response = _customer_reply(customer, ticket, clarification)
        assert customer.get(f"/tickets/{ticket}/processing").json()["human_clarification"] is None
    assert response.status_code == 201, response.text
    assert response.json()["sender_type"] == "customer"
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
    ).fetchone()[0] == before
    assert handoff.db.execute(
        "select status, human_clarification_id from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("open", None)
    assert handoff.db.execute(
        "select count(*) from public.audit_logs where action='ticket.customer_replied' "
        "and metadata->>'ticket_id'=%s", (str(ticket),),
    ).fetchone() == (1,)


def test_human_clarification_projection_is_bound_visible_and_owned(client, handoff):
    ticket = handoff.assigned_ticket(status="in_progress")
    with as_user(ADMIN_ID, client) as admin:
        request = _message(admin, ticket, request_reply=True)
        assert request.status_code == 201, request.text
        clarification = request.json()["clarification_id"]
        assert _message(admin, ticket, content="Ordinary later reply.").status_code == 201
        assert _message(admin, ticket, content="Private note.", visibility="internal").status_code == 201
        assert admin.get(f"/tickets/{ticket}/processing").status_code == 403
    with as_user(CUSTOMER_ID, client) as customer:
        page = customer.get(f"/tickets/{ticket}/messages?offset=1&limit=1").json()
        assert all(message["id"] != clarification for message in page["items"])
        result = customer.get(f"/tickets/{ticket}/processing")
        assert result.status_code == 200
        assert result.json()["human_clarification"] == {
            "id": clarification, "content": "Could you confirm the delivery address?",
        }
        # An inconsistent association must fail closed, even if it still
        # references a real administrator message on this ticket.
        handoff.db.execute("update public.ticket_messages set is_internal=true where id=%s", (clarification,))
        assert customer.get(f"/tickets/{ticket}/processing").json()["human_clarification"] is None
    other = create_user(role="customer")
    try:
        with as_user(other.id, client) as customer:
            assert customer.get(f"/tickets/{ticket}/processing").status_code == 404
    finally:
        delete_user(other)


def test_customer_reply_must_answer_the_exact_bound_clarification(client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    with as_user(ADMIN_ID, client) as admin:
        assert _message(admin, ticket, request_reply=True).status_code == 201
    stale = handoff.admin_message(ticket, "An older question")
    with as_user(CUSTOMER_ID, client) as customer:
        assert _customer_reply(customer, ticket, stale).status_code == 409
    assert handoff.db.execute(
        "select status from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("waiting_customer",)


def test_customer_reply_cannot_confirm_a_refund_in_human_mode(client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    with as_user(ADMIN_ID, client) as admin:
        clarification = _message(admin, ticket, request_reply=True).json()["clarification_id"]
    with as_user(CUSTOMER_ID, client) as customer:
        assert _customer_reply(
            customer, ticket, clarification, confirm=True,
            content="I confirm the full-order refund request",
        ).status_code == 422
        assert _customer_reply(
            customer, ticket, clarification, order_id=str(order),
        ).status_code == 422
    assert handoff.db.execute(
        "select status, human_clarification_id from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("waiting_customer", uuid.UUID(clarification))


def test_customer_reply_requires_customer_ownership(client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    with as_user(ADMIN_ID, client) as admin:
        clarification = _message(admin, ticket, request_reply=True).json()["clarification_id"]
    with as_user(TEST_USERS["carol"], client) as carol:
        assert _customer_reply(carol, ticket, clarification).status_code == 404


# ---------------------------------------------------------------------------
# Controlled return to AI
# ---------------------------------------------------------------------------


def test_return_to_ai_binds_the_exact_input_and_queues_one_nonfinancial_job(
    admin_client, handoff
):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    prior = handoff.job(ticket, generation=1)
    bound = handoff.customer_message(ticket, "The package was damaged.")

    take = _takeover(admin_client, ticket)
    assert take.status_code == 200, take.text
    marker = _marker(admin_client, ticket)

    response = client_return(admin_client, ticket, bound, marker)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["assignment"] == {"type": "ai", "admin_id": None}
    assert body["job"]["generation"] == 2
    assert body["job"]["source"] == "return_to_ai"
    assert body["job"]["work_scope"] == "nonfinancial"
    assert body["job"]["input_message_id"] == str(bound)
    assert body["superseded_escalation_ids"] == []

    job = body["job"]["id"]
    assert handoff.db.execute(
        "select ticket_id, generation, source, predecessor_id, work_scope, return_input_id "
        "from shoppilot_ticket.jobs where id=%s", (job,),
    ).fetchone() == (ticket, 2, "return_to_ai", prior, "nonfinancial", bound)
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
    ).fetchone() == (2,)
    actions = {row[0] for row in handoff.db.execute(
        "select action from public.audit_logs where metadata->>'ticket_id'=%s", (str(ticket),),
    )}
    assert {"ticket.returned_to_ai", "ticket_job.queued"} <= actions
    receipt = handoff.db.execute(
        "select operation, job_id, message_id, expected_state from "
        "shoppilot_ticket.ticket_operations where ticket_id=%s and operation='return_to_ai'",
        (ticket,),
    ).fetchone()
    assert receipt[0] == "return_to_ai" and receipt[2] is None
    assert receipt[1] == uuid.UUID(job) and receipt[3] == marker


def client_return(client, ticket, bound, marker=None):
    payload = {"expected_state": marker or _marker(client, ticket),
               "client_request_id": str(uuid4()), "reason_code": "handoff_complete",
               "input_message_id": str(bound)}
    return client.post(f"/admin/tickets/{ticket}/return-to-ai", json=payload)


def test_return_to_ai_never_substitutes_a_newer_customer_message(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    handoff.job(ticket, generation=1)
    bound = handoff.customer_message(ticket, "The first report.")
    assert _takeover(admin_client, ticket).status_code == 200
    newer = handoff.customer_message(ticket, "Actually, something else.")
    response = _return(admin_client, ticket, bound)
    assert response.status_code == 409 and "newer" in response.text
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
    ).fetchone() == (1,)
    # The newer message is a valid replacement once it is explicitly selected.
    assert _return(admin_client, ticket, newer).status_code == 200


def test_return_to_ai_replays_and_refuses_a_changed_request(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    handoff.job(ticket, generation=1)
    message = handoff.customer_message(ticket)
    assert _takeover(admin_client, ticket).status_code == 200
    marker = _marker(admin_client, ticket)
    request_id = str(uuid4())
    payload = {"expected_state": marker, "client_request_id": request_id,
               "reason_code": "handoff_complete", "input_message_id": str(message)}
    first = admin_client.post(f"/admin/tickets/{ticket}/return-to-ai", json=payload)
    assert first.status_code == 200, first.text
    replay = admin_client.post(f"/admin/tickets/{ticket}/return-to-ai", json=payload)
    assert replay.status_code == 200
    assert replay.json() | {"replayed": False} == first.json()
    conflict = admin_client.post(
        f"/admin/tickets/{ticket}/return-to-ai",
        json={**payload, "reason_code": "customer_followup"},
    )
    assert conflict.status_code == 409
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
    ).fetchone() == (2,)


def test_return_to_ai_requires_newer_exact_customer_input(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    older = handoff.customer_message(ticket, "Old question")
    handoff.job(ticket, generation=1)
    assert _takeover(admin_client, ticket).status_code == 200
    response = _return(admin_client, ticket, older)
    assert response.status_code == 409 and "predates" in response.text
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
    ).fetchone() == (1,)


def test_return_to_ai_refuses_an_input_from_another_ticket(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    handoff.job(ticket, generation=1)
    other = handoff.ticket(order_id=order, status="open")
    foreign = handoff.customer_message(other)
    assert _takeover(admin_client, ticket).status_code == 200
    assert _return(admin_client, ticket, foreign).status_code == 422


def test_return_to_ai_refuses_without_a_predecessor(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    message = handoff.customer_message(ticket)
    assert _takeover(admin_client, ticket).status_code == 200
    response = _return(admin_client, ticket, message)
    assert response.status_code == 409 and "previous" in response.text


def test_return_to_ai_refuses_an_active_job(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    handoff.job(ticket, generation=1)
    message = handoff.customer_message(ticket)
    handoff.job(ticket, generation=2, status="queued")
    response = _return(admin_client, ticket, message)
    assert response.status_code == 409 and "active" in response.text
    assert handoff.db.execute(
        "select assigned_to_type from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("admin",)


def test_return_to_ai_refuses_an_orphaned_pending_refund_and_preserves_it(
    admin_client, handoff
):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    job = handoff.job(ticket, generation=1)
    decision = handoff.refund(ticket, job, order)
    message = handoff.customer_message(ticket)
    snapshot = handoff.db.execute(
        "select to_jsonb(d)::text from shoppilot_ticket.refund_decisions d where id=%s",
        (decision,),
    ).fetchone()[0]
    response = _return(admin_client, ticket, message)
    assert response.status_code == 409 and "proposal" in response.text
    assert handoff.db.execute(
        "select to_jsonb(d)::text from shoppilot_ticket.refund_decisions d where id=%s",
        (decision,),
    ).fetchone()[0] == snapshot
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
    ).fetchone() == (1,)


def test_return_to_ai_exposes_the_blocked_reason_in_the_handoff_state(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    job = handoff.job(ticket, generation=1)
    handoff.refund(ticket, job, order)
    body = _state(admin_client, ticket)
    assert body["return_to_ai"]["eligible"] is False
    assert body["return_to_ai"]["reason"] == "financial_review_pending"
    assert body["return_to_ai"]["input_message_id"] is None


def test_same_request_key_serializes_across_tickets(admin_client, handoff):
    order = handoff.order()
    first = handoff.ticket(order_id=order, status="open")
    second = handoff.ticket(order_id=order, status="open")
    request_id = str(uuid4())
    assert admin_client.post(
        f"/admin/tickets/{first}/takeover",
        json={"expected_state": _marker(admin_client, first),
              "client_request_id": request_id},
    ).status_code == 200
    assert admin_client.post(
        f"/admin/tickets/{second}/takeover",
        json={"expected_state": _marker(admin_client, second),
              "client_request_id": request_id},
    ).status_code == 409


def test_concurrent_clarification_and_return_commit_exactly_one(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(status="in_progress", order_id=order)
    handoff.job(ticket, generation=1)
    message = handoff.customer_message(ticket)
    marker = _marker(admin_client, ticket)
    barrier = Barrier(2)

    def clarify():
        with psycopg.connect(API_DATABASE_URL) as conn:
            barrier.wait()
            return conn.execute(
                "select shoppilot_ticket.admin_ticket_message(%s,%s,%s,%s,'customer',%s,true)",
                (ADMIN_ID, ticket, uuid4(), marker, "Which address?"),
            ).fetchone()[0]

    def hand_back():
        with psycopg.connect(API_DATABASE_URL) as conn:
            barrier.wait()
            return conn.execute(
                "select shoppilot_ticket.admin_return_to_ai(%s,%s,%s,%s,'handoff_complete',null,%s)",
                (ADMIN_ID, ticket, uuid4(), marker, message),
            ).fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result() for future in (pool.submit(clarify), pool.submit(hand_back))]

    assert len([result for result in results if "error" not in result]) == 1, results
    status, clarification, assignment = handoff.db.execute(
        "select status, human_clarification_id, assigned_to_type from public.tickets where id=%s",
        (ticket,),
    ).fetchone()
    if status == "waiting_customer":
        assert clarification is not None and assignment == "admin"
        assert handoff.db.execute(
            "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
        ).fetchone() == (1,)
    else:
        assert assignment == "ai" and status == "in_progress"
        assert handoff.db.execute(
            "select count(*) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
        ).fetchone() == (2,)


# ---------------------------------------------------------------------------
# Work-scope inheritance and the nonfinancial worker boundary
# ---------------------------------------------------------------------------


def _insert_job(handoff, ticket, generation, *, source="reply", predecessor=None,
                work_scope="standard"):
    return handoff.db.execute(
        "insert into shoppilot_ticket.jobs(ticket_id,generation,source,predecessor_id,"
        "work_scope,status,outcome,outcome_digest,completed_at) values "
        "(%s,%s,%s,%s,%s,'succeeded','resolved',%s,clock_timestamp()) returning id",
        (ticket, generation, source, predecessor, work_scope, b"\x03" * 32),
    ).fetchone()[0]


@pytest.mark.parametrize(
    ("requested", "expected"),
    [("standard", "standard"), ("nonfinancial", "nonfinancial")],
)
def test_standard_predecessor_scope_inheritance(handoff, requested, expected):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    prior = _insert_job(handoff, ticket, 1, source="created")
    successor = _insert_job(handoff, ticket, 2, predecessor=prior, work_scope=requested)
    assert handoff.db.execute(
        "select work_scope from shoppilot_ticket.jobs where id=%s", (successor,),
    ).fetchone() == (expected,)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [("standard", "nonfinancial"), ("nonfinancial", "nonfinancial")],
)
@pytest.mark.parametrize("source", ["reply", "recovery", "reopen"])
def test_nonfinancial_predecessor_cannot_be_weakened(handoff, requested, expected, source):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    prior = _insert_job(handoff, ticket, 1, source="created", work_scope="nonfinancial")
    successor = _insert_job(handoff, ticket, 2, source=source, predecessor=prior, work_scope=requested)
    assert handoff.db.execute(
        "select work_scope from shoppilot_ticket.jobs where id=%s", (successor,),
    ).fetchone() == (expected,)


def test_persisted_scope_is_immutable(handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    job = _insert_job(handoff, ticket, 1, source="created", work_scope="nonfinancial")
    with pytest.raises(psycopg.errors.CheckViolation):
        handoff.db.execute(
            "update shoppilot_ticket.jobs set work_scope='standard' where id=%s", (job,),
        )
    assert handoff.db.execute(
        "select work_scope from shoppilot_ticket.jobs where id=%s", (job,),
    ).fetchone() == ("nonfinancial",)


def test_cross_ticket_predecessor_is_rejected(handoff):
    order = handoff.order()
    first = handoff.ticket(order_id=order, status="open")
    second = handoff.ticket(order_id=order, status="open")
    prior = _insert_job(handoff, first, 1, source="created", work_scope="nonfinancial")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        _insert_job(handoff, second, 2, predecessor=prior)


def test_nonfinancial_job_cannot_read_or_publish_financial_facts(queue_db, admin_client, handoff):
    admin, dsn = queue_db
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    handoff.job(ticket, generation=1)
    bound = handoff.customer_message(ticket, "Please replace the damaged item.")
    assert _takeover(admin_client, ticket).status_code == 200
    scheduled = _return(admin_client, ticket, bound)
    assert scheduled.status_code == 200, scheduled.text
    job = scheduled.json()["job"]["id"]
    assert admin.execute(
        "select count(*) from shoppilot_ticket.jobs where status in ('queued','running')"
    ).fetchone() == (1,)

    with psycopg.connect(dsn) as worker:
        claim = worker.execute("select shoppilot_ticket.claim(%s)", (uuid4(),)).fetchone()[0]
        assert str(claim["id"]) == job
        params = (claim["id"], claim["token"])
        assert worker.execute("select shoppilot_ticket.start(%s,%s)", params).fetchone()[0]
        context = worker.execute(
            "select shoppilot_ticket.load_context(%s,%s)", params,
        ).fetchone()[0]
        assert context["work_scope"] == "nonfinancial"
        # The bound input is what the worker sees, never a newer message.
        assert context["reply"] == "Please replace the damaged item."
        assert worker.execute(
            "select shoppilot_ticket.read_return_facts(%s,%s)", params,
        ).fetchone()[0] is None
        result = worker.execute(
            "select shoppilot_ticket.complete(%s,%s,%s)",
            (*params, Jsonb({"route": "refund_request", "evidence": None})),
        ).fetchone()[0]
        assert result["status"] == "escalated"
        assert result["refund_decision_id"] is None

    assert admin.execute(
        "select e.type::text, e.proposed_action->>'reason' from public.escalations e "
        "where e.ticket_id=%s and e.status='pending'", (ticket,),
    ).fetchone() == ("verify_facts", "nonfinancial_scope")
    assert admin.execute(
        "select count(*) from shoppilot_ticket.refund_decisions where ticket_id=%s", (ticket,),
    ).fetchone() == (0,)


# ---------------------------------------------------------------------------
# PATCH restrictions
# ---------------------------------------------------------------------------


def test_patch_human_owned_ticket_requires_the_assigned_administrator(client, handoff):
    ticket = handoff.assigned_ticket(status="in_progress")
    other_admin = create_user(role="admin")
    try:
        with as_user(other_admin.id, client) as other:
            response = other.patch(f"/tickets/{ticket}", json={"priority": "high"})
        assert response.status_code == 403
        assert handoff.db.execute(
            "select priority from public.tickets where id=%s", (ticket,),
        ).fetchone() == ("medium",)
    finally:
        delete_user(other_admin)


def test_patch_cannot_manufacture_escalation_or_dismiss_a_review(admin_client, handoff):
    order = handoff.order()
    escalated = handoff.ticket(order_id=order)
    assert admin_client.patch(f"/tickets/{escalated}", json={"status": "open"}).status_code == 409
    assert handoff.db.execute(
        "select status from public.tickets where id=%s", (escalated,),
    ).fetchone() == ("escalated",)

    ai_ticket = handoff.ticket(order_id=order, status="in_progress")
    assert admin_client.patch(
        f"/tickets/{ai_ticket}", json={"status": "escalated"},
    ).status_code == 409
    assert admin_client.patch(
        f"/tickets/{ai_ticket}", json={"status": "waiting_customer"},
    ).status_code == 409


def test_patch_resolution_fails_closed_on_a_pending_financial_review(admin_client, handoff):
    order = handoff.order()
    pending = handoff.ticket(order_id=order, status="in_progress")
    job = handoff.job(pending)
    handoff.refund(pending, job, order)
    response = admin_client.patch(f"/tickets/{pending}", json={"status": "resolved"})
    assert response.status_code == 409 and "financial_review_pending" in response.text
    assert handoff.db.execute(
        "select status from public.tickets where id=%s", (pending,),
    ).fetchone() == ("in_progress",)


def test_patch_resolution_fails_closed_on_an_unsettled_refund(admin_client, handoff):
    order = handoff.order()
    approved = handoff.ticket(order_id=order, status="in_progress")
    other_job = handoff.job(approved)
    handoff.approved_refund(approved, other_job, order)
    response = admin_client.patch(f"/tickets/{approved}", json={"status": "resolved"})
    assert response.status_code == 409 and "refund_unsettled" in response.text
    assert handoff.db.execute(
        "select status from public.tickets where id=%s", (approved,),
    ).fetchone() == ("in_progress",)


def test_patch_cannot_resolve_ai_owned_ticket_without_a_blocker(admin_client, handoff):
    ticket = handoff.ticket(status="in_progress")
    assert handoff.db.execute(
        "select shoppilot_ticket.ticket_resolution_block(%s)", (ticket,),
    ).fetchone() == (None,)
    response = admin_client.patch(f"/tickets/{ticket}", json={"status": "resolved"})
    assert response.status_code == 409, response.text
    assert handoff.db.execute(
        "select status from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("in_progress",)


def test_patch_resolution_still_works_for_a_resolvable_nonfinancial_ticket(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.assigned_ticket(order_id=order, status="in_progress")
    handoff.job(ticket, outcome="resolved")
    response = admin_client.patch(f"/tickets/{ticket}", json={"status": "resolved"})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "resolved"


# ---------------------------------------------------------------------------
# Receipt privacy and lost acknowledgements
# ---------------------------------------------------------------------------


def test_receipts_are_default_deny_and_never_mutable(admin_db):
    assert admin_db.execute(
        "select relrowsecurity from pg_class "
        "where oid='shoppilot_ticket.ticket_operations'::regclass"
    ).fetchone() == (True,)
    assert admin_db.execute(
        "select count(*) from pg_policies where schemaname='shoppilot_ticket' "
        "and tablename='ticket_operations'"
    ).fetchone() == (0,)
    for role in ("shoppilot_api", "shoppilot_ticket_worker", "authenticated", "anon"):
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert not admin_db.execute(
                "select has_table_privilege(%s,'shoppilot_ticket.ticket_operations',%s)",
                (role, privilege),
            ).fetchone()[0], (role, privilege)


def test_receipt_replay_after_state_change_still_requires_current_admin(admin_client, handoff):
    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    marker = _marker(admin_client, ticket)
    request_id = str(uuid4())
    assert admin_client.post(
        f"/admin/tickets/{ticket}/takeover",
        json={"expected_state": marker, "client_request_id": request_id},
    ).status_code == 200
    replay = (
        "select shoppilot_ticket.admin_ticket_operation(%s,%s,'takeover',%s,%s,"
        "null,null,null,null,null,null,null)"
    )
    assert handoff.db.execute(
        replay, (ADMIN_ID, ticket, request_id, marker),
    ).fetchone()[0]["replayed"] is True

    handoff.db.execute(
        "update auth.users set banned_until=clock_timestamp()+interval '1 day' where id=%s",
        (ADMIN_ID,),
    )
    try:
        assert handoff.db.execute(
            replay, (ADMIN_ID, ticket, request_id, marker),
        ).fetchone()[0] == {"error": "forbidden"}
    finally:
        handoff.db.execute(
            "update auth.users set banned_until=null where id=%s", (ADMIN_ID,),
        )


def test_lost_commit_acknowledgement_is_reconciled_without_a_second_write(
    admin_client, handoff, monkeypatch
):
    from app.services import ticket_handoff as handoff_service

    order = handoff.order()
    ticket = handoff.ticket(order_id=order, status="open")
    marker = _marker(admin_client, ticket)
    payload = {"expected_state": marker, "client_request_id": str(uuid4())}

    original_commit = psycopg.AsyncConnection.commit
    original_write = handoff_service.handoff_repository.takeover
    connection = None

    async def remember_connection(cursor, params):
        nonlocal connection
        connection = cursor.connection
        return await original_write(cursor, params)

    async def fail_write_commit(self):
        if self is not connection:
            return await original_commit(self)
        await original_commit(self)
        raise psycopg.OperationalError("acknowledgement lost")

    with monkeypatch.context() as patch:
        patch.setattr(handoff_service.handoff_repository, "takeover", remember_connection)
        patch.setattr(psycopg.AsyncConnection, "commit", fail_write_commit)
        response = admin_client.post(f"/admin/tickets/{ticket}/takeover", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["replayed"] is True
    assert handoff.db.execute(
        "select count(*) from shoppilot_ticket.ticket_operations where ticket_id=%s",
        (ticket,),
    ).fetchone() == (1,)
