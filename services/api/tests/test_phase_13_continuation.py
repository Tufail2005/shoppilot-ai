"""Phase 13 Part 3 continuation-boundary regressions.

Part 3 adds no continuation runtime: no supported downstream business
operation exists for any committed human decision, so a decision must never
create, unlock or re-trigger automated work. These tests prove that boundary
and re-assert the Part 1-2 financial and privilege invariants around it. They
use the marker-verified disposable stack and remove every fixture they create.
"""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier

import psycopg
import pytest

from tests.conftest import TEST_USERS
from tests.test_phase_12_queue import queue_db
from tests.test_phase_13_escalation_review import ADMIN_ID, admin_db, fixtures  # noqa: F401 - fixture
from tests.test_phase_13_human_decisions import (  # noqa: F401 - fixtures
    _api_connection,
    _decision,
    _generic,
    _payload,
    finance,
    generic,
)


def _ticket(db, target):
    return db.execute("select ticket_id from public.escalations where id=%s", (target,)).fetchone()[0]


def _job_state(db, ticket):
    return db.execute(
        "select count(*), coalesce(max(generation),0) from shoppilot_ticket.jobs where ticket_id=%s", (ticket,),
    ).fetchone()


def _messages(db, ticket):
    return db.execute("select count(*) from public.ticket_messages where ticket_id=%s", (ticket,)).fetchone()[0]


def _queued_events(db, ticket):
    return db.execute(
        "select count(*) from public.audit_logs where action='ticket_job.queued' and metadata->>'ticket_id'=%s",
        (str(ticket),),
    ).fetchone()[0]


def _escalations(db, ticket):
    return db.execute("select count(*) from public.escalations where ticket_id=%s", (ticket,)).fetchone()[0]


def _probe_scheduling(db, ticket):
    """Real (non-dry-run) attempts on every existing scheduling operation."""
    predecessor = db.execute(
        "select id from shoppilot_ticket.jobs where ticket_id=%s order by generation desc limit 1", (ticket,),
    ).fetchone()[0]
    return {
        operation: db.execute(
            "select shoppilot_ticket.schedule_existing(%s,%s,%s,false)", (ticket, operation, predecessor),
        ).fetchone()[0]
        for operation in ("reopen", "recovery")
    } | {
        "historical": db.execute(
            "select shoppilot_ticket.schedule_existing(%s,'historical',null,false)", (ticket,),
        ).fetchone()[0],
    }


def _assert_no_continuation(db, ticket, jobs, messages, queued_events):
    # No job, generation, escalation or customer message is produced by a
    # decision, and the ticket is not silently reopened or handed to a human.
    assert _job_state(db, ticket) == jobs
    assert _escalations(db, ticket) == 1
    assert _messages(db, ticket) == messages
    assert db.execute(
        "select status::text,assigned_to_type::text,assigned_admin_id from public.tickets where id=%s", (ticket,),
    ).fetchone() == ("escalated", "ai", None)
    assert _queued_events(db, ticket) == queued_events
    probes = _probe_scheduling(db, ticket)
    assert "scheduled" not in probes.values(), probes
    # An operator can force `escalated -> open`, but no scheduling operation
    # then reprocesses the decided ticket.
    db.execute("update public.tickets set status='open' where id=%s", (ticket,))
    probes = _probe_scheduling(db, ticket)
    assert "scheduled" not in probes.values(), probes
    assert _job_state(db, ticket) == jobs
    assert _messages(db, ticket) == messages
    assert db.execute("select status::text from public.tickets where id=%s", (ticket,)).fetchone() == ("open",)
    assert db.execute(
        "select count(*) from public.escalations where ticket_id=%s and status='pending'", (ticket,),
    ).fetchone() == (0,)


def test_generic_rejections_create_no_continuation(generic):
    db = generic.db
    for kind in ("verify_facts", "support_remedy"):
        target = _generic(generic, kind)
        ticket = _ticket(db, target)
        before = _job_state(db, ticket), _messages(db, ticket), _queued_events(db, ticket)
        result = _decision(db, target, "reject", _payload(db, target, reason=f"Reviewed {kind}"))
        assert result["outcome"] == "rejected"
        _assert_no_continuation(db, ticket, before[0], before[1] + 1, before[2])
        assert db.execute(
            "select count(*) from shoppilot_ticket.refund_decisions where ticket_id=%s", (ticket,),
        ).fetchone() == (0,)


@pytest.mark.parametrize("finance", ["50.01"], indirect=True)
def test_approved_refund_creates_no_continuation(finance):
    db = finance.db
    target, refund = finance.proposal()
    ticket = finance.tickets[-1]
    before = _job_state(db, ticket), _messages(db, ticket), _queued_events(db, ticket)
    payload = _payload(db, target, reason="Amount approval")
    approved = _decision(db, target, "approve", payload)
    assert approved["status"] == "approved"
    assert approved["refund"]["settlement"] == "not_settled"
    assert approved["refund"]["reserved_amount"] == "50.01"
    assert finance.reserved() == Decimal("50.01")
    _assert_no_continuation(db, ticket, before[0], before[1] + 1, before[2])

    # Replay confirms the committed receipt without touching financial state
    # or publishing a second customer message.
    snapshot = db.execute("select to_jsonb(d) from shoppilot_ticket.refund_decisions d where id=%s", (refund,)).fetchone()
    assert _decision(db, target, "approve", payload, receipt=True) == approved | {"replayed": True}
    assert db.execute("select to_jsonb(d) from shoppilot_ticket.refund_decisions d where id=%s", (refund,)).fetchone() == snapshot
    assert db.execute(
        "select count(*) from shoppilot_ticket.escalation_decisions where escalation_id=%s", (target,),
    ).fetchone() == (1,)
    assert _job_state(db, ticket) == before[0]
    assert _messages(db, ticket) == before[1] + 1

    # Settlement, reservation release and a second reservation stay impossible.
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        db.execute("update shoppilot_ticket.refund_decisions set settlement='settled' where id=%s", (refund,))
    confirmation = db.execute(
        "select confirmation_message_id from shoppilot_ticket.refund_decisions where id=%s", (refund,),
    ).fetchone()[0]
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        job = db.execute(
            "insert into shoppilot_ticket.jobs(ticket_id,generation,source,status,outcome,outcome_digest,"
            "completed_at) values(%s,2,'created','succeeded','escalated',%s,clock_timestamp()) returning id",
            (ticket, b"\x03" * 32),
        ).fetchone()[0]
        db.execute(
            "insert into shoppilot_ticket.refund_decisions(ticket_id,job_id,order_id,facts_revision,policy_id,"
            "confirmation_message_id,calculated_amount,disposition,reason,reserved_amount) values("
            "%s,%s,%s,1,%s,%s,50.01,'internally_approved','within_limit',50.01)",
            (ticket, job, finance.order, finance.policy, confirmation),
        )
    assert finance.reserved() == Decimal("50.01")


@pytest.mark.parametrize("finance", ["50.01"], indirect=True)
def test_rejected_refund_creates_no_continuation(finance):
    db = finance.db
    target, refund = finance.proposal()
    ticket = finance.tickets[-1]
    before = _job_state(db, ticket), _messages(db, ticket), _queued_events(db, ticket)
    rejected = _decision(db, target, "reject", _payload(db, target, reason="Declined after review"))
    assert rejected["status"] == "rejected"
    assert rejected["refund"]["reason"] == "human_rejected"
    assert rejected["refund"]["reserved_amount"] == "0.00"
    assert finance.reserved() == 0
    _assert_no_continuation(db, ticket, before[0], before[1] + 1, before[2])
    # No replacement proposal for the same unchanged request.
    assert db.execute(
        "select count(*) from shoppilot_ticket.refund_decisions where ticket_id=%s", (ticket,),
    ).fetchone() == (1,)
    assert db.execute(
        "select disposition,reason,reserved_amount from shoppilot_ticket.refund_decisions where id=%s", (refund,),
    ).fetchone() == ("rejected", "human_rejected", Decimal(0))


@pytest.mark.parametrize("finance", ["50.00"], indirect=True)
def test_acknowledged_fulfillment_creates_no_continuation(finance):
    db = finance.db
    target, refund = finance.proposal()
    ticket = finance.tickets[-1]
    before = _job_state(db, ticket), _messages(db, ticket), _queued_events(db, ticket)
    snapshot = db.execute("select to_jsonb(d) from shoppilot_ticket.refund_decisions d where id=%s", (refund,)).fetchone()
    acknowledged = _decision(db, target, "acknowledge", _payload(db, target, reason="Fulfilment reviewed"))
    assert acknowledged["status"] == "acknowledged"
    assert acknowledged["refund"]["settlement"] == "not_settled"
    assert acknowledged["refund"]["reserved_amount"] == "50.00"
    assert db.execute("select to_jsonb(d) from shoppilot_ticket.refund_decisions d where id=%s", (refund,)).fetchone() == snapshot
    _assert_no_continuation(db, ticket, before[0], before[1] + 1, before[2])
    # Acknowledgement resolves nothing and claims no money movement.
    assert db.execute("select status::text from public.escalations where id=%s", (target,)).fetchone() == ("acknowledged",)
    assert db.execute(
        "select count(*) from public.audit_logs where action in "
        "('refund.settled','refund.released','refund.fulfilled','ticket.resolved') and metadata->>'ticket_id'=%s",
        (str(ticket),),
    ).fetchone() == (0,)


def test_concurrent_decisions_create_no_jobs(finance):
    db = finance.db
    target, _ = finance.proposal()
    ticket = finance.tickets[-1]
    before = _job_state(db, ticket)
    payloads = [_payload(db, target) for _ in range(2)]
    ready = Barrier(2, timeout=5)
    other_admin = TEST_USERS["carol"]
    db.execute("update public.profiles set role='admin' where id=%s", (other_admin,))
    try:
        def approve(index):
            with _api_connection() as api:
                ready.wait()
                return _decision(api, target, "approve", payloads[index], actor=(ADMIN_ID, other_admin)[index])
        with ThreadPoolExecutor(2) as executor:
            results = list(executor.map(approve, (0, 1)))
    finally:
        db.execute("update public.profiles set role='customer' where id=%s", (other_admin,))
    assert sum(row.get("status") == "approved" for row in results) == 1
    assert [row["error"] for row in results if "error" in row] == ["terminal"]
    assert _job_state(db, ticket) == before
    assert _escalations(db, ticket) == 1
    assert db.execute(
        "select count(*) from shoppilot_ticket.escalation_decisions where escalation_id=%s", (target,),
    ).fetchone() == (1,)
    assert finance.reserved() == Decimal("50.01")


def test_legacy_escalation_is_not_continuable(fixtures):
    db = fixtures.db
    legacy = db.execute(
        "insert into public.escalations(conversation_id,type) values (%s,'verify_facts') returning id",
        (fixtures.conversation(),),
    ).fetchone()[0]
    fixtures.created["escalations"].append(legacy)
    assert _decision(db, legacy, "reject", {"client_request_id": "0" * 8 + "-0000-0000-0000-000000000000",
                                            "expected_fingerprint": "a" * 64, "reason": "Legacy"},
                     ) == {"error": "not_found"}
    assert db.execute("select status::text from public.escalations where id=%s", (legacy,)).fetchone() == ("pending",)
    assert db.execute("select count(*) from shoppilot_ticket.escalation_decisions where escalation_id=%s",
                      (legacy,)).fetchone() == (0,)


def test_supersession_is_not_continuation_authority(generic):
    db = generic.db
    target = _generic(generic)
    ticket = _ticket(db, target)
    before = _job_state(db, ticket), _messages(db, ticket)
    db.execute("delete from shoppilot_ticket.synthetic_activation where singleton")
    # A structurally valid proposal is never superseded by gate state alone.
    assert db.execute("select shoppilot_ticket.supersede_stale_escalation(%s)", (target,)).fetchone()[0] == {
        "error": "not_stale",
    }
    assert db.execute("select status::text from public.escalations where id=%s", (target,)).fetchone() == ("pending",)
    assert _job_state(db, ticket) == before[0]
    # Terminal decisions are immutable and a decided ticket never re-schedules.
    assert _decision(db, target, "reject", _payload(db, target, reason="Terminal guard"))["status"] == "rejected"
    assert db.execute("select shoppilot_ticket.supersede_stale_escalation(%s)", (target,)).fetchone()[0] == {
        "error": "terminal",
    }
    assert "scheduled" not in _probe_scheduling(db, ticket).values()
    assert _job_state(db, ticket) == before[0]
    assert db.execute("select status::text from public.escalations where id=%s", (target,)).fetchone() == ("rejected",)


def test_worker_and_api_have_no_continuation_authority(queue_db, fixtures):
    db, worker_dsn = queue_db
    target = _generic(fixtures)
    worker_calls = (
        "select count(*) from shoppilot_ticket.escalation_decisions",
        "select count(*) from public.escalations",
        "select shoppilot_ticket.decide_escalation(null,null,null,null,null,null)",
        "select shoppilot_ticket.admin_escalation_decision(null,null,null,null,null,null)",
        "select shoppilot_ticket.escalation_review_facts(null)",
        "select shoppilot_ticket.supersede_stale_escalation(null)",
    )
    with psycopg.connect(worker_dsn) as worker:
        for statement in worker_calls:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), worker.transaction():
                worker.execute(statement)
    with _api_connection() as api:
        for statement in (
            "select count(*) from shoppilot_ticket.escalation_decisions",
            "select count(*) from public.escalations",
            "select shoppilot_ticket.supersede_stale_escalation(null)",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), api.transaction():
                api.execute(statement)
    # The receipt and supersession helpers stay owner-only.
    assert db.execute(
        "select array(select coalesce(r.rolname,'PUBLIC') from aclexplode(p.proacl) a "
        "left join pg_roles r on r.oid=a.grantee where a.privilege_type='EXECUTE' order by 1) "
        "from pg_proc p where p.pronamespace='shoppilot_ticket'::regnamespace and p.proname=%s",
        ("supersede_stale_escalation",),
    ).fetchone()[0] == ["postgres"]
    assert db.execute(
        "select has_function_privilege('shoppilot_ticket_worker',"
        "'shoppilot_ticket.supersede_stale_escalation(uuid)','EXECUTE')"
    ).fetchone() == (False,)
    # The denied calls changed nothing.
    assert db.execute("select status::text from public.escalations where id=%s", (target,)).fetchone() == ("pending",)


def test_no_continuation_endpoint(admin_client, generic):
    target = _generic(generic)
    response = admin_client.post(f"/admin/escalations/{target}/continue", json={})
    assert response.status_code == 404
    assert "continue" not in response.text.lower()
