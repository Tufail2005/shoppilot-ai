"""Serialized outcomes across Phase 13 operation families on real PostgreSQL."""

import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from uuid import uuid4

import psycopg
import pytest

from tests.conftest import ADMIN_DATABASE_URL, API_DATABASE_URL
from tests.security_support import create_user, delete_user
from tests.test_phase_12_queue import queue_db  # noqa: F401
from tests.test_phase_13_handoff import (  # noqa: F401
    ADMIN_ID, _marker, _takeover, admin_db, handoff,
)
from tests.test_phase_13_human_decisions import _decision, _payload


def _observe_wait(db, first, second, *, first_dsn=API_DATABASE_URL, second_dsn=API_DATABASE_URL):
    waiting_pid = Queue()

    def wait_for_first():
        with psycopg.connect(second_dsn, options="-c statement_timeout=12s") as conn:
            waiting_pid.put(conn.info.backend_pid)
            return second(conn)

    with psycopg.connect(first_dsn, options="-c statement_timeout=12s") as leader:
        first_result = first(leader)
        with ThreadPoolExecutor(max_workers=1) as pool:
            follower = pool.submit(wait_for_first)
            pid = waiting_pid.get(timeout=5)
            locks = []
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not follower.done():
                    locks = db.execute(
                        "select locktype from pg_locks where pid=%s and not granted "
                        "and %s=any(pg_blocking_pids(pid))",
                        (pid, leader.info.backend_pid),
                    ).fetchall()
                    if locks:
                        break
                    time.sleep(.02)
            finally:
                leader.commit()
            second_result = follower.result(timeout=12)
            assert locks, (first_result, second_result)
            return first_result, second_result, {lock[0] for lock in locks}


def _take(conn, actor, ticket, key, marker):
    return conn.execute(
        "select shoppilot_ticket.admin_takeover(%s,%s,%s,%s,null)",
        (actor, ticket, key, marker),
    ).fetchone()[0]


def _return(conn, actor, ticket, key, marker, message):
    return conn.execute(
        "select shoppilot_ticket.admin_return_to_ai(%s,%s,%s,%s,'handoff_complete',null,%s)",
        (actor, ticket, key, marker, message),
    ).fetchone()[0]


@pytest.mark.parametrize("decision_first", [True, False])
def test_decision_and_takeover_share_rows_but_not_request_keys(admin_client, handoff, decision_first):
    ticket = handoff.ticket(order_id=handoff.order())
    escalation = handoff.escalation(ticket, handoff.job(ticket))
    payload = _payload(handoff.db, escalation, reason="The required evidence is missing.")
    marker = _marker(admin_client, ticket)
    decide = lambda conn: _decision(conn, escalation, "reject", payload)
    take = lambda conn: _take(conn, ADMIN_ID, ticket, payload["client_request_id"], marker)
    first, second, locks = _observe_wait(handoff.db, *((decide, take) if decision_first else (take, decide)))
    assert "advisory" not in locks
    accepted, refused = (first, second) if decision_first else (second, first)
    assert accepted["outcome"] == "rejected"
    assert refused == {"error": "stale_state" if decision_first else "pending_review"}
    assert handoff.db.execute("select assigned_to_type from public.tickets where id=%s", (ticket,)).fetchone() == ("ai",)


@pytest.mark.parametrize("decision_first", [True, False])
def test_decision_and_return_serialize_on_shared_order(admin_client, handoff, decision_first):
    order = handoff.order()
    reviewed = handoff.ticket(order_id=order)
    escalation = handoff.escalation(reviewed, handoff.job(reviewed))
    serving = handoff.assigned_ticket(status="in_progress", order_id=order)
    handoff.job(serving)
    message = handoff.customer_message(serving)
    marker = _marker(admin_client, serving)
    payload = _payload(handoff.db, escalation, reason="Trusted facts are incomplete.")
    decide = lambda conn: _decision(conn, escalation, "reject", payload)
    hand_back = lambda conn: _return(conn, ADMIN_ID, serving, payload["client_request_id"], marker, message)
    first, second, locks = _observe_wait(handoff.db, *((decide, hand_back) if decision_first else (hand_back, decide)))
    assert "advisory" not in locks
    decision, handoff_result = (first, second) if decision_first else (second, first)
    assert decision["outcome"] == "rejected"
    assert handoff_result["job"]["generation"] == 2
    assert handoff_result["job"]["work_scope"] == "nonfinancial"
    assert handoff_result["job"]["input_message_id"] == str(message)


@pytest.mark.parametrize("family", ["decision", "handoff"])
def test_same_family_key_waits_on_advisory_lock_before_ticket_rows(admin_client, handoff, family):
    key = uuid4()
    calls = []
    for _ in range(2):
        ticket = handoff.ticket(status="escalated" if family == "decision" else "open")
        if family == "decision":
            escalation = handoff.escalation(ticket, handoff.job(ticket))
            payload = _payload(handoff.db, escalation, reason="Need more facts.", client_request_id=key)
            calls.append(lambda conn, e=escalation, p=payload: _decision(conn, e, "reject", p))
        else:
            marker = _marker(admin_client, ticket)
            calls.append(lambda conn, t=ticket, m=marker: _take(conn, ADMIN_ID, t, key, m))
    first, second, locks = _observe_wait(handoff.db, *calls)
    assert first["replayed"] is False
    assert second == {"error": "idempotency_conflict"}
    assert locks == {"advisory"}


@pytest.mark.parametrize("operation", ["takeover", "return"])
@pytest.mark.parametrize("demotion_first", [True, False])
def test_assignment_mutations_serialize_with_demotion(handoff, operation, demotion_first):
    admin = create_user(role="admin")
    try:
        if operation == "return":
            ticket = handoff.assigned_ticket(admin_id=admin.id)
            handoff.job(ticket)
            message = handoff.customer_message(ticket)
        else:
            ticket = handoff.ticket(status="open")
        marker = handoff.db.execute("select shoppilot_ticket.ticket_state_marker(%s)", (ticket,)).fetchone()[0]
        key = uuid4()

        def change_assignment(conn):
            return (_return(conn, admin.id, ticket, key, marker, message) if operation == "return"
                    else _take(conn, admin.id, ticket, key, marker))

        def demote(conn):
            # Retain the profile lock even if the demotion trigger refuses the
            # UPDATE. This makes the refusal-first order observable to the waiter.
            conn.execute("select id from public.profiles where id=%s for no key update", (admin.id,))
            try:
                with conn.transaction():
                    conn.execute("update public.profiles set role='customer' where id=%s", (admin.id,))
            except psycopg.errors.CheckViolation:
                return False
            return True

        if demotion_first:
            demoted, assignment, _ = _observe_wait(handoff.db, demote, change_assignment,
                                                   first_dsn=ADMIN_DATABASE_URL)
            assert demoted is (operation == "takeover")
            if demoted:
                assert assignment == {"error": "forbidden"}
            else:
                assert assignment["assignment"]["type"] == "ai"
        else:
            assignment, demoted, _ = _observe_wait(handoff.db, change_assignment, demote,
                                                   second_dsn=ADMIN_DATABASE_URL)
            assert assignment["assignment"]["type"] == ("admin" if operation == "takeover" else "ai")
            assert demoted is (operation == "return")
    finally:
        if operation == "takeover" and "ticket" in locals():
            handoff.db.execute(
                "update public.tickets set assigned_to_type='ai',assigned_admin_id=null where id=%s", (ticket,),
            )
        delete_user(admin)


@pytest.mark.parametrize("takeover_first", [True, False])
def test_worker_publication_fences_against_takeover(admin_client, handoff, queue_db, takeover_first):
    _, dsn = queue_db
    ticket = handoff.ticket(status="open")
    job = handoff.job(ticket, status="queued")
    with psycopg.connect(dsn, autocommit=True) as worker:
        claim = worker.execute("select shoppilot_ticket.claim(%s)", (uuid4(),)).fetchone()[0]
        assert str(job) == claim["id"]
        assert worker.execute("select shoppilot_ticket.start(%s,%s)", (job, claim["token"])).fetchone()[0]
    marker = _marker(admin_client, ticket)
    key = uuid4()
    take = lambda conn: _take(conn, ADMIN_ID, ticket, key, marker)
    complete = lambda conn: conn.execute(
        """select shoppilot_ticket.complete(%s,%s,'{"route":"missing"}')""",
        (job, claim["token"]),
    ).fetchone()[0]
    if takeover_first:
        first, second, _ = _observe_wait(handoff.db, take, complete, second_dsn=dsn)
        assert first["invalidated_job"]["id"] == str(job)
        assert second is None
    else:
        first, second, _ = _observe_wait(handoff.db, complete, take, first_dsn=dsn)
        assert first["status"] == "escalated"
        assert second == {"error": "stale_state"}
    assert handoff.db.execute(
        "select count(*) from public.ticket_messages where ai_job_id=%s", (job,),
    ).fetchone() == (0 if takeover_first else 1,)


def test_takeover_rolls_back_early_supersession_if_later_review_blocks(admin_client, handoff):
    ticket = handoff.ticket()
    before = handoff.escalation(ticket, handoff.job(ticket, generation=1))
    current = handoff.escalation(ticket, handoff.job(ticket, generation=2))
    stale_id = "00000000-0000-0000-0000-000000000001"
    current_id = "00000000-0000-0000-0000-000000000002"
    handoff.db.execute("update public.escalations set id=%s where id=%s", (stale_id, before))
    handoff.db.execute("update public.escalations set id=%s where id=%s", (current_id, current))
    assert _takeover(admin_client, ticket).status_code == 409
    assert handoff.db.execute(
        "select status,resolved_at from public.escalations where ticket_id=%s order by id", (ticket,),
    ).fetchall() == [("pending", None), ("pending", None)]
    assert handoff.db.execute(
        "select count(*) from public.audit_logs where action='escalation.superseded' and metadata->>'ticket_id'=%s",
        (str(ticket),),
    ).fetchone() == (0,)
