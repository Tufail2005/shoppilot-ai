import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from pydantic import SecretStr

from app import auth
from app.services import escalations as escalation_service
from tests.conftest import ADMIN_DATABASE_URL, API_DATABASE_URL, TEST_USERS
from tests.security_support import LOCAL_SERVICE_ROLE_KEY, LOCAL_SUPABASE_URL, create_user, delete_user, require_stack
from tests.test_phase_12_financial_facts import (
    complete_refund,
    confirm_refund,
    enqueue_refund_ticket,
    refund_claim,
    seed_current_order,
)
from tests.test_phase_12_queue import queue_db
from tests.test_phase_13_escalation_review import ADMIN_ID, CUSTOMER_ID, admin_db, fixtures


def _fingerprint(db, target):
    return db.execute(
        "select shoppilot_ticket.escalation_review_facts(%s)->>'fingerprint'", (target,),
    ).fetchone()[0]


def _payload(db, target, **extra):
    return {"expected_fingerprint": _fingerprint(db, target), "client_request_id": str(uuid4()), **extra}


def _decision(conn, target, action, payload, *, actor=ADMIN_ID, receipt=False):
    statement = (
        "select shoppilot_ticket.admin_escalation_decision(%s,%s,%s,%s,%s,%s)" if receipt
        else "select shoppilot_ticket.decide_escalation(%s,%s,%s,%s,%s,%s)"
    )
    return conn.execute(statement, (
        actor, target, action, payload["expected_fingerprint"], payload["client_request_id"], payload.get("reason"),
    )).fetchone()[0]


@contextmanager
def _api_connection():
    with psycopg.connect(API_DATABASE_URL, options="-c lock_timeout=4s -c statement_timeout=5s") as conn:
        yield conn


def _post(client, target, action, payload):
    response = client.post(f"/admin/escalations/{target}/{action}", json=payload)
    assert response.headers["Cache-Control"] == "no-store"
    return response


def _generic(fixtures, kind="verify_facts"):
    ticket = fixtures.ticket()
    return fixtures.escalation(ticket, fixtures.job(ticket), kind=kind)


@pytest.fixture
def generic(fixtures):
    # Use the fixture cleanup after deleting its receipt and generated message.
    try:
        yield fixtures
    finally:
        db = fixtures.db
        with db.transaction():
            ids = fixtures.created["escalations"]
            db.execute(
                "delete from public.audit_logs where metadata->>'receipt_id' in "
                "(select id::text from shoppilot_ticket.escalation_decisions where escalation_id=any(%s)) "
                "or (action='escalation.superseded' and metadata->>'escalation_id'=any(%s))",
                (ids, [str(value) for value in ids]),
            )
            messages = db.execute(
                "delete from shoppilot_ticket.escalation_decisions where escalation_id=any(%s) returning message_id",
                (ids,),
            ).fetchall()
            db.execute("delete from public.ticket_messages where id=any(%s)", ([row[0] for row in messages],))


class Finance:
    def __init__(self, db, worker_dsn, gross, *, customer_id=CUSTOMER_ID):
        self.db = db
        self.worker_dsn = worker_dsn
        self.customer_id = customer_id
        self.order, self.product, self.policy, self.facts = seed_current_order(db, gross, customer_id=customer_id)
        self.tickets = []

    def prepare(self):
        ticket = enqueue_refund_ticket(
            self.db, self.order, "I request a full refund for my linked order", customer_id=self.customer_id,
        )
        self.tickets.append(ticket)
        with psycopg.connect(self.worker_dsn, autocommit=True) as worker:
            prompt = complete_refund(worker, refund_claim(worker))
            assert prompt["status"] == "waiting_customer"
            confirm_refund(self.db, ticket, prompt["message_id"], customer_id=self.customer_id)
            return refund_claim(worker)

    def proposal(self):
        params = self.prepare()
        with psycopg.connect(self.worker_dsn, autocommit=True) as worker:
            result = complete_refund(worker, params)
        assert result["status"] == "escalated" and result["refund_decision_id"]
        return result["escalation_id"], result["refund_decision_id"]

    def import_facts(self, **fields):
        return self.db.execute(
            "select shoppilot_ticket.append_order_facts(%s,%s)",
            (self.order, Jsonb(self.facts | {"revision": 2, "source_ref": "phase13-revised"} | fields)),
        ).fetchone()[0]

    def reserved(self):
        return self.db.execute(
            "select coalesce(sum(reserved_amount),0) from shoppilot_ticket.refund_decisions where order_id=%s",
            (self.order,),
        ).fetchone()[0]

    def cleanup(self):
        with self.db.transaction():
            self.db.execute(
                "delete from public.audit_logs where metadata->>'ticket_id'=any(%s) "
                "or metadata->>'order_id'=%s or metadata->>'policy_id'=%s "
                "or metadata->>'receipt_id' in "
                "(select id::text from shoppilot_ticket.escalation_decisions where ticket_id=any(%s))",
                ([str(t) for t in self.tickets], str(self.order), str(self.policy), self.tickets),
            )
            self.db.execute("delete from shoppilot_ticket.escalation_decisions where ticket_id=any(%s)", (self.tickets,))
            self.db.execute("delete from public.escalations where ticket_id=any(%s)", (self.tickets,))
            self.db.execute("delete from shoppilot_ticket.refund_decisions where order_id=%s", (self.order,))
            self.db.execute(
                "delete from public.ticket_messages where ticket_id=any(%s) and in_reply_to_message_id is not null",
                (self.tickets,),
            )
            self.db.execute("delete from public.ticket_messages where ticket_id=any(%s)", (self.tickets,))
            self.db.execute("delete from shoppilot_ticket.jobs where ticket_id=any(%s) and generation>1", (self.tickets,))
            self.db.execute("delete from shoppilot_ticket.jobs where ticket_id=any(%s)", (self.tickets,))
            self.db.execute("delete from public.tickets where id=any(%s)", (self.tickets,))
            self.db.execute("alter table shoppilot_ticket.order_facts disable trigger order_facts_immutable")
            self.db.execute("delete from shoppilot_ticket.order_facts where order_id=%s", (self.order,))
            self.db.execute("alter table shoppilot_ticket.order_facts enable trigger order_facts_immutable")
            self.db.execute("alter table shoppilot_ticket.return_policies disable trigger return_policies_immutable")
            self.db.execute("delete from shoppilot_ticket.return_policies where id=%s", (self.policy,))
            self.db.execute("alter table shoppilot_ticket.return_policies enable trigger return_policies_immutable")
            self.db.execute("delete from public.order_items where order_id=%s", (self.order,))
            self.db.execute("delete from public.orders where id=%s", (self.order,))
            self.db.execute("delete from public.products where id=%s", (self.product,))
            self.db.execute("delete from shoppilot_ticket.synthetic_activation")
            self.db.execute(
                "delete from public.audit_logs where action='ticket_finance.synthetic_enabled' "
                "and metadata->>'environment_marker'=shobj_description("
                "(select oid from pg_database where datname=current_database()),'pg_database')"
            )


@pytest.fixture
def finance(queue_db, request):
    setup = Finance(*queue_db, getattr(request, "param", "50.01"))
    try:
        yield setup
    finally:
        setup.cleanup()


def test_anonymous_decision_is_401(client, generic):
    target = _generic(generic)
    payload = _payload(generic.db, target, reason="Needs review")
    assert _post(client, target, "reject", payload).status_code == 401


def test_non_admin_decision_is_403(customer_client, generic):
    target = _generic(generic)
    payload = _payload(generic.db, target, reason="Needs review")
    assert _post(customer_client, target, "reject", payload).status_code == 403


def test_missing_admin_profile_is_403(unknown_user_client, generic):
    target = _generic(generic)
    payload = _payload(generic.db, target, reason="Needs review")
    assert _post(unknown_user_client, target, "reject", payload).status_code == 403


def test_strict_admin_decision_body(admin_client, generic):
    target = _generic(generic)
    payload = _payload(generic.db, target, reason="Needs review")
    for override in ("actor_id", "role", "amount", "currency", "customer_id", "financial_mode_enabled"):
        result = _post(admin_client, target, "reject", payload | {override: "do not echo"})
        assert result.status_code == 422 and "do not echo" not in result.text
    assert _post(admin_client, target, "reject", payload | {"reason": None}).status_code == 422
    assert _post(admin_client, target, "reject", payload | {"expected_fingerprint": "a" * 63}).status_code == 422
    with _api_connection() as api:
        assert _decision(api, target, "reject", payload, actor=CUSTOMER_ID) == {"error": "forbidden"}
    assert _post(admin_client, uuid4(), "reject", payload).status_code == 404


@pytest.mark.parametrize("path", [
    "/admin/escalations?status=private-validation-sentinel",
    "/admin/tickets/private-validation-sentinel/handoff-state",
])
def test_admin_read_validation_does_not_echo_input(admin_client, path):
    response = admin_client.get(path)
    assert response.status_code == 422
    assert response.headers["Cache-Control"] == "no-store"
    assert "private-validation-sentinel" not in response.text


def test_auth_database_failure_is_sanitized_and_no_store(admin_client, generic, monkeypatch):
    target = _generic(generic)
    payload = _payload(generic.db, target, reason="Needs review")

    async def unavailable(*args, **kwargs):
        raise psycopg.OperationalError("internal database error")

    monkeypatch.setattr(auth.auth_service, "get_user_role", unavailable)
    response = _post(admin_client, target, "reject", payload)
    assert response.status_code == 503
    assert "internal database error" not in response.text


def test_decision_actor_is_the_verified_local_jwt_subject(client, generic, monkeypatch):
    require_stack()
    monkeypatch.setattr(auth.settings, "supabase_url", LOCAL_SUPABASE_URL)
    monkeypatch.setattr(auth.settings, "supabase_service_role_key", SecretStr(LOCAL_SERVICE_ROLE_KEY))
    actor = create_user(role="admin")
    try:
        db = generic.db
        target = _generic(generic)
        payload = _payload(db, target, reason="JWT identity review")
        path = f"/admin/escalations/{target}/reject"
        assert client.post(path, headers={"Authorization": "Bearer invalid-token"}, json=payload).status_code == 401
        reply = client.post(path, headers={"Authorization": f"Bearer {actor.access_token}"}, json=payload)
        assert reply.status_code == 200, reply.text
        assert db.execute(
            "select actor_id::text from shoppilot_ticket.escalation_decisions where id=%s",
            (reply.json()["decision_id"],),
        ).fetchone() == (str(actor.id),)
    finally:
        delete_user(actor)


def test_legacy_and_invalid_proposals_cannot_be_decided(admin_client, generic):
    db = generic.db
    legacy = db.execute(
        "insert into public.escalations(conversation_id,type) values (%s,'verify_facts') returning id",
        (generic.conversation(),),
    ).fetchone()[0]
    generic.created["escalations"].append(legacy)
    assert _post(admin_client, legacy, "reject", _payload(db, legacy, reason="Review")).status_code == 404
    invalid = _generic(generic)
    db.execute("update public.escalations set proposed_action='[]'::jsonb where id=%s", (invalid,))
    assert _post(admin_client, invalid, "reject", _payload(db, invalid, reason="Review")).status_code == 409
    assert db.execute("select count(*) from shoppilot_ticket.escalation_decisions where escalation_id=any(%s)", (
        [legacy, invalid],
    )).fetchone() == (0,)


@pytest.mark.parametrize("kind", ["verify_facts", "support_remedy"])
def test_rejection_replay_and_message(admin_client, generic, kind):
    target = _generic(generic, kind)
    db = generic.db
    payload = _payload(db, target, reason="  Internal \t review  ")
    assert _post(admin_client, target, "approve", payload).status_code == 409
    assert _post(admin_client, target, "reject", payload | {"expected_fingerprint": "0" * 64}).status_code == 409
    response = _post(admin_client, target, "reject", payload)
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["outcome"] == "rejected" and not first["replayed"] and first["refund"] is None
    assert first["reason_present"] and "Internal" not in response.text
    assert _post(admin_client, target, "reject", payload | {"reason": "Internal review"}).json() == first | {"replayed": True}
    assert _post(admin_client, target, "reject", payload | {"reason": "Different decision"}).status_code == 409
    assert _post(admin_client, target, "acknowledge", payload).status_code == 409
    assert _post(admin_client, target, "reject", payload | {"client_request_id": str(uuid4())}).status_code == 409
    assert db.execute(
        "select sender_type::text,sender_id::text,is_internal,content,t.status::text,"
        "(select count(*) from shoppilot_ticket.jobs where ticket_id=t.id) "
        "from public.ticket_messages m join public.tickets t on t.id=m.ticket_id where m.id=%s",
        (first["message"]["id"],),
    ).fetchone() == (
        "admin", str(ADMIN_ID), False, "A team member reviewed this request. No further automatic action was taken.",
        "escalated", 1,
    )
    assert db.execute(
        "select decision_reason,actor_id::text,actor_role::text from shoppilot_ticket.escalation_decisions where id=%s",
        (first["decision_id"],),
    ).fetchone() == ("Internal review", str(ADMIN_ID), "admin")
    assert db.execute("select count(*) from public.audit_logs where metadata->>'receipt_id'=%s", (
        first["decision_id"],
    )).fetchone() == (1,)


def test_unicode_reason_character_boundaries(admin_client, generic):
    target = _generic(generic)
    db = generic.db
    payload = _payload(db, target, reason="界" * 500)
    with _api_connection() as api:
        assert _decision(api, target, "reject", payload | {"reason": "界" * 501}) == {"error": "invalid"}
    for reason in ("界" * 501, "名", "\t\n\v", "a\u0000bc"):
        assert _post(admin_client, target, "reject", payload | {"reason": reason}).status_code == 422
    assert _post(admin_client, target, "reject", payload).status_code == 200
    assert db.execute(
        "select char_length(decision_reason),octet_length(decision_reason) "
        "from shoppilot_ticket.escalation_decisions where escalation_id=%s", (target,),
    ).fetchone() == (500, 1500)


@pytest.mark.parametrize("different_target,different_reason", [(False, False), (False, True), (True, False)])
def test_request_key_race(generic, different_target, different_reason):
    db = generic.db
    first = _generic(generic)
    second = _generic(generic) if different_target else first
    payload = _payload(db, first, reason="First reason")
    other = payload | {
        "expected_fingerprint": _fingerprint(db, second),
        "reason": "Other reason" if different_reason else payload["reason"],
    }
    ready = Barrier(2, timeout=5)

    def submit(args):
        with _api_connection() as api:
            ready.wait()
            return _decision(api, args[0], "reject", args[1])

    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(submit, ((first, payload), (second, other))))
    winners = [row for row in results if row.get("replayed") is False]
    assert len(winners) == 1
    if different_target or different_reason:
        assert {"error": "idempotency_conflict"} in results
    else:
        assert winners[0] | {"replayed": True} in results
    assert db.execute(
        "select count(*) from shoppilot_ticket.escalation_decisions where client_request_id=%s",
        (payload["client_request_id"],),
    ).fetchone() == (1,)
    assert db.execute(
        "select count(*) from public.audit_logs where metadata->>'receipt_id'=%s", (winners[0]["decision_id"],),
    ).fetchone() == (1,)


def test_approval_reconstructs_financial_history(admin_client, finance):
    target, refund = finance.proposal()
    db = finance.db
    payload = _payload(db, target, reason="Internal amount review")
    response = _post(admin_client, target, "approve", payload)
    assert response.status_code == 200, response.text
    approved = response.json()
    assert approved["status"] == "approved"
    assert approved["refund"] == {
        "decision_id": refund, "reason": "human_approved", "disposition": "internally_approved",
        "currency": "USD", "calculated_amount": "50.01", "reserved_amount": "50.01", "settlement": "not_settled",
    }
    assert finance.reserved() == Decimal("50.01")
    assert db.execute(
        "select prior_disposition,prior_reason,prior_reserved_amount,calculated_amount,settlement "
        "from shoppilot_ticket.escalation_decisions where id=%s", (approved["decision_id"],),
    ).fetchone() == ("pending_review", "above_limit", Decimal(0), Decimal("50.01"), "not_settled")
    assert db.execute(
        "select action from public.audit_logs where metadata->>'receipt_id'=%s order by action",
        (approved["decision_id"],),
    ).fetchall() == [("escalation.approved",), ("refund.reserved",)]
    assert db.execute("select content from public.ticket_messages where id=%s", (approved["message"]["id"],)).fetchone() == (
        "A team member approved the calculated refund of USD 50.01 for internal processing. "
        "No refund has been settled and no money has been transferred.",
    )
    db.execute("update public.tickets set status='open' where id=%s", (finance.tickets[-1],))
    db.execute("delete from shoppilot_ticket.synthetic_activation")
    assert _post(admin_client, target, "approve", payload).json() == approved | {"replayed": True}
    assert finance.reserved() == Decimal("50.01")


def test_refund_rejection_when_gate_disabled(admin_client, finance):
    target, _ = finance.proposal()
    finance.db.execute("delete from shoppilot_ticket.synthetic_activation")
    payload = _payload(finance.db, target, reason="Needs another review")
    assert _post(admin_client, target, "approve", payload).status_code == 409
    assert finance.reserved() == 0
    result = _post(admin_client, target, "reject", payload)
    assert result.status_code == 200, result.text
    assert result.json()["refund"]["reason"] == "human_rejected"
    assert result.json()["refund"]["calculated_amount"] == "50.01"
    assert result.json()["refund"]["reserved_amount"] == "0.00"
    assert finance.reserved() == 0


@pytest.mark.parametrize("finance", ["50.00"], indirect=True)
def test_acknowledgement_preserves_reservation(admin_client, finance):
    target, refund = finance.proposal()
    db = finance.db
    before = db.execute("select to_jsonb(d) from shoppilot_ticket.refund_decisions d where id=%s", (refund,)).fetchone()
    db.execute("delete from shoppilot_ticket.synthetic_activation")
    payload = _payload(db, target, reason="Reviewed")
    assert _post(admin_client, target, "reject", payload).status_code == 409
    result = _post(admin_client, target, "acknowledge", payload)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "acknowledged"
    assert result.json()["refund"]["settlement"] == "not_settled"
    assert result.json()["refund"]["reserved_amount"] == "50.00"
    assert db.execute("select to_jsonb(d) from shoppilot_ticket.refund_decisions d where id=%s", (refund,)).fetchone() == before
    assert [item["id"] for item in admin_client.get("/admin/escalations?status=acknowledged").json()["items"]] == [target]


@pytest.mark.parametrize("change", ["fact_revision", "amount", "binding", "order_status", "balance", "verified_origin"])
def test_financial_revalidation_refuses_changed_evidence(admin_client, finance, change):
    target, refund = finance.proposal()
    db = finance.db
    old = _payload(db, target)
    if change == "fact_revision":
        finance.import_facts()
    elif change == "amount":
        db.execute("update shoppilot_ticket.refund_decisions set calculated_amount=51 where id=%s", (refund,))
    elif change == "binding":
        db.execute("update public.ticket_messages set content='Invalid confirmation' where id=("
                   "select confirmation_message_id from shoppilot_ticket.refund_decisions where id=%s)", (refund,))
    elif change == "order_status":
        db.execute("update public.orders set status='refunded' where id=%s", (finance.order,))
    elif change == "balance":
        finance.import_facts(completed_external_refunds="5.00")
    else:
        db.execute(
            "insert into shoppilot_ticket.order_facts(order_id,revision,origin,source_ref) "
            "values (%s,2,'verified','verified-origin-fixture')", (finance.order,),
        )
    current = _payload(db, target)
    assert current["expected_fingerprint"] != old["expected_fingerprint"]
    assert _post(admin_client, target, "approve", old).status_code == 409
    assert _post(admin_client, target, "approve", current).status_code == 409
    assert finance.reserved() == 0


@pytest.mark.parametrize("same_escalation", [False, True])
def test_same_order_competing_humans(finance, same_escalation):
    first = finance.proposal()[0]
    targets = [first, first if same_escalation else finance.proposal()[0]]
    payloads = [_payload(finance.db, target) for target in targets]
    ready = Barrier(2, timeout=5)
    other_admin = TEST_USERS["carol"]

    def approve(index):
        with _api_connection() as api:
            ready.wait()
            return _decision(api, targets[index], "approve", payloads[index], actor=(ADMIN_ID, other_admin)[index])

    finance.db.execute("update public.profiles set role='admin' where id=%s", (other_admin,))
    try:
        with ThreadPoolExecutor(2) as executor:
            results = list(executor.map(approve, (0, 1)))
    finally:
        finance.db.execute("update public.profiles set role='customer' where id=%s", (other_admin,))
    assert sum(row.get("status") == "approved" for row in results) == 1
    errors_seen = [row["error"] for row in results if "error" in row]
    assert len(errors_seen) == 1
    assert errors_seen[0] in (("terminal",) if same_escalation else ("incompatible_state", "stale_fingerprint"))
    assert finance.reserved() == Decimal("50.01")


def test_worker_and_human_compete_after_fact_import(finance):
    target, _ = finance.proposal()
    old = _payload(finance.db, target)
    finance.import_facts(discount="0.01", settled_amount="50.00")
    params = finance.prepare()
    ready = Barrier(2, timeout=5)

    def worker():
        with psycopg.connect(finance.worker_dsn) as conn:
            ready.wait()
            return complete_refund(conn, params)

    with ThreadPoolExecutor(1) as executor, _api_connection() as api:
        future = executor.submit(worker)
        ready.wait()
        assert _decision(api, target, "approve", old) == {"error": "stale_fingerprint"}
        api.commit()
        assert future.result(timeout=5)["refund_decision_id"]
    assert finance.reserved() == Decimal("50.00")


def test_import_commits_before_waiting_human_revalidates(finance):
    target, _ = finance.proposal()
    payload = _payload(finance.db, target)

    def approve():
        with _api_connection() as api:
            return _decision(api, target, "approve", payload)

    db = finance.db
    with ThreadPoolExecutor(1) as executor:
        with db.transaction():
            assert finance.import_facts(conflicting=True) == 2
            pending = executor.submit(approve)
            with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as observer:
                _wait_for_lock(observer, db.info.backend_pid)
        assert pending.result(timeout=5) == {"error": "stale_fingerprint"}
    assert finance.reserved() == 0


def _wait_for_lock(observer, blocker_pid):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        if observer.execute(
            "select exists(select 1 from pg_stat_activity a where %s=any(pg_blocking_pids(a.pid)))",
            (blocker_pid,),
        ).fetchone()[0]:
            return
        time.sleep(.01)
    pytest.fail("expected to observe a PostgreSQL lock wait")


@pytest.mark.parametrize("worker", [False, True])
@pytest.mark.parametrize("disable_first", [False, True])
def test_gate_disablement_is_ordered_with_reservation(queue_db, worker, disable_first):
    setup = Finance(*queue_db, "50.00" if worker else "50.01")
    db = setup.db
    try:
        if worker:
            params = setup.prepare()
            dsn = setup.worker_dsn
        else:
            target, _ = setup.proposal()
            payload = _payload(db, target)
            dsn = API_DATABASE_URL

        def write(conn):
            return complete_refund(conn, params) if worker else _decision(conn, target, "approve", payload)

        def reserve():
            with psycopg.connect(dsn, options="-c lock_timeout=4s") as conn:
                return write(conn)

        def disable():
            with psycopg.connect(ADMIN_DATABASE_URL, options="-c lock_timeout=4s") as owner:
                owner.execute("delete from shoppilot_ticket.synthetic_activation")

        with ThreadPoolExecutor(1) as executor:
            if disable_first:
                with db.transaction():
                    db.execute("delete from shoppilot_ticket.synthetic_activation")
                    pending = executor.submit(reserve)
                    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as observer:
                        _wait_for_lock(observer, db.info.backend_pid)
                result = pending.result(timeout=5)
                assert result == {"error": "evidence_changed" if worker else "stale_fingerprint"}
                assert setup.reserved() == 0
            else:
                with psycopg.connect(dsn, options="-c lock_timeout=4s") as conn:
                    result = write(conn)
                    assert result.get("refund_decision_id") if worker else result.get("status") == "approved"
                    pending = executor.submit(disable)
                    _wait_for_lock(db, conn.info.backend_pid)
                pending.result(timeout=5)
                assert setup.reserved() == Decimal("50.00" if worker else "50.01")
    finally:
        setup.cleanup()


def test_private_supersession_and_resolution_metadata(generic):
    db = generic.db
    target = _generic(generic)
    assert db.execute(
        "select shoppilot_ticket.supersede_stale_escalation(%s)", (target,),
    ).fetchone()[0] == {"error": "not_stale"}
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        db.execute("update public.escalations set resolved_at=now() where id=%s", (target,))
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        db.execute("update public.escalations set status='acknowledged' where id=%s", (target,))
    with _api_connection() as api:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), api.transaction():
            api.execute("select shoppilot_ticket.supersede_stale_escalation(%s)", (target,))
    db.execute("update public.tickets set status='open' where id=(select ticket_id from public.escalations where id=%s)", (target,))
    ticket = generic.created["tickets"][0]
    assert db.execute("select shoppilot_ticket.schedule_existing(%s,'historical',null)", (ticket,)).fetchone() == (
        "pending_review",
    )
    assert db.execute(
        "select shoppilot_ticket.supersede_stale_escalation(%s)", (target,),
    ).fetchone()[0] == {"status": "superseded"}
    assert db.execute(
        "select status::text,resolved_at is not null,resolved_by from public.escalations where id=%s", (target,),
    ).fetchone() == ("superseded", True, None)
    assert db.execute(
        "select actor_type::text,actor_id,metadata->>'reason' from public.audit_logs "
        "where action='escalation.superseded' and metadata->>'escalation_id'=%s", (str(target),),
    ).fetchone() == ("system", None, "proposal_stale")
    assert db.execute("select shoppilot_ticket.schedule_existing(%s,'historical',null)", (ticket,)).fetchone() == (
        "already_enrolled",
    )


def test_decision_acl_and_receipt_constraints(queue_db, generic):
    db, worker_dsn = queue_db
    target = _generic(generic)
    payload = _payload(db, target, reason="Relational integrity")
    with _api_connection() as api:
        result = _decision(api, target, "reject", payload)
    assert result["outcome"] == "rejected"
    functions = (
        "decide_escalation(uuid,uuid,text,text,uuid,text)",
        "admin_escalation_decision(uuid,uuid,text,text,uuid,text)",
        "supersede_stale_escalation(uuid)",
    )
    for role in ("anon", "authenticated", "service_role", "shoppilot_ticket_worker"):
        for function in functions:
            assert db.execute("select has_function_privilege(%s,%s,'EXECUTE')", (
                role, f"shoppilot_ticket.{function}",
            )).fetchone() == (False,)
    with psycopg.connect(worker_dsn) as worker:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), worker.transaction():
            _decision(worker, target, "reject", payload)
    with _api_connection() as api:
        for table in ("shoppilot_ticket.escalation_decisions", "shoppilot_ticket.refund_decisions", "public.escalations"):
            assert not api.execute(
                "select has_table_privilege(%s,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')", (table,),
            ).fetchone()[0]
        with pytest.raises(psycopg.errors.InsufficientPrivilege), api.transaction():
            api.execute("delete from shoppilot_ticket.escalation_decisions where id=%s", (result["decision_id"],))
        with pytest.raises(psycopg.errors.InsufficientPrivilege), api.transaction():
            api.execute("update shoppilot_ticket.escalation_decisions set decision_reason='Changed'")
    for query in (
        "update shoppilot_ticket.escalation_decisions set ticket_id=gen_random_uuid() where id=%s",
        "update shoppilot_ticket.escalation_decisions set job_id=gen_random_uuid() where id=%s",
        "update shoppilot_ticket.escalation_decisions set message_id=gen_random_uuid() where id=%s",
    ):
        with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
            db.execute(query, (result["decision_id"],))


def test_fingerprint_binds_owner_and_full_proposal(generic):
    db = generic.db
    target = _generic(generic)
    first = _fingerprint(db, target)
    with db.transaction(force_rollback=True):
        db.execute("alter table public.tickets disable trigger tickets_phase12_guard")
        db.execute(
            "update public.tickets set customer_id=%s where id=(select ticket_id from public.escalations where id=%s)",
            (ADMIN_ID, target),
        )
        assert _fingerprint(db, target) != first
    with db.transaction(force_rollback=True):
        db.execute("update public.escalations set proposed_action=proposed_action||'{\"new_field\":true}' where id=%s", (target,))
        assert _fingerprint(db, target) != first


def test_role_change_wins_before_decision_and_revokes_replay(generic):
    db = generic.db
    target = _generic(generic)
    payload = _payload(db, target, reason="Role lock test")

    def submit():
        with _api_connection() as api:
            return _decision(api, target, "reject", payload)

    try:
        with ThreadPoolExecutor(1) as executor:
            with db.transaction():
                db.execute("update public.profiles set role='customer' where id=%s", (ADMIN_ID,))
                pending = executor.submit(submit)
                with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as observer:
                    _wait_for_lock(observer, db.info.backend_pid)
            assert pending.result(timeout=5) == {"error": "forbidden"}
        db.execute("update public.profiles set role='admin' where id=%s", (ADMIN_ID,))
        assert submit()["outcome"] == "rejected"
        db.execute("update public.profiles set role='customer' where id=%s", (ADMIN_ID,))
        assert submit() == {"error": "forbidden"}
        with _api_connection() as api:
            assert _decision(api, target, "reject", payload, receipt=True) == {"error": "forbidden"}
    finally:
        db.execute("update public.profiles set role='admin' where id=%s", (ADMIN_ID,))


def test_admin_profile_deletion_keeps_historical_subject(generic):
    db = generic.db
    target = _generic(generic)
    payload = _payload(db, target, reason="Historical attribution")
    actor = uuid4()
    db.execute("insert into auth.users(id) values (%s)", (actor,))
    try:
        db.execute("update public.profiles set role='admin' where id=%s", (actor,))
        with _api_connection() as api:
            result = _decision(api, target, "reject", payload, actor=actor)
        assert result["outcome"] == "rejected"
    finally:
        db.execute("delete from auth.users where id=%s", (actor,))
    assert db.execute("select resolved_at is not null,resolved_by from public.escalations where id=%s", (
        target,
    )).fetchone() == (True, None)
    assert db.execute("select actor_id,actor_role::text from shoppilot_ticket.escalation_decisions where id=%s", (
        result["decision_id"],
    )).fetchone() == (actor, "admin")


def test_audit_failure_rolls_back_financial_decision(admin_client, finance):
    target, refund = finance.proposal()
    db = finance.db
    db.execute(
        "alter table public.audit_logs add constraint phase13_test_deny_reservation_audit "
        "check (action<>'refund.reserved') not valid"
    )
    try:
        response = _post(admin_client, target, "approve", _payload(db, target))
        assert response.status_code == 500
        assert "phase13_test_deny_reservation_audit" not in response.text
    finally:
        db.execute("alter table public.audit_logs drop constraint phase13_test_deny_reservation_audit")
    assert db.execute(
        "select e.status::text,e.resolved_at,d.disposition,d.reserved_amount "
        "from public.escalations e join shoppilot_ticket.refund_decisions d on d.id=e.refund_decision_id "
        "where e.id=%s and d.id=%s", (target, refund),
    ).fetchone() == ("pending", None, "pending_review", Decimal(0))
    assert db.execute(
        "select (select count(*) from shoppilot_ticket.escalation_decisions where escalation_id=%s),"
        "(select count(*) from public.ticket_messages where ticket_id=%s and sender_type='admin'),"
        "(select count(*) from public.audit_logs where action='escalation.approved' and metadata->>'escalation_id'=%s)",
        (target, finance.tickets[-1], target),
    ).fetchone() == (0, 0, 0)


@pytest.mark.parametrize("commit_outcome", ["before", "after", "reconciliation"])
def test_uncertain_commit_is_reconciled_without_a_second_write(admin_client, finance, monkeypatch, commit_outcome):
    db = finance.db
    target, _ = finance.proposal()
    payload = _payload(db, target, reason="Transport fixture")
    original_commit = psycopg.AsyncConnection.commit
    original_write = escalation_service.escalations_repository.decide
    connection = None

    async def remember_connection(cursor, params):
        nonlocal connection
        connection = cursor.connection
        return await original_write(cursor, params)

    async def lose_commit(self):
        if self is not connection:
            return await original_commit(self)
        if commit_outcome != "before":
            await original_commit(self)
        raise psycopg.OperationalError("injected acknowledgement failure")

    async def fail_receipt(cursor, params):
        raise psycopg.OperationalError("injected reconciliation failure")

    with monkeypatch.context() as patch:
        patch.setattr(escalation_service.escalations_repository, "decide", remember_connection)
        patch.setattr(psycopg.AsyncConnection, "commit", lose_commit)
        if commit_outcome == "reconciliation":
            patch.setattr(escalation_service.escalations_repository, "decision_receipt", fail_receipt)
        reply = _post(admin_client, target, "approve", payload)
    assert reply.status_code == (200 if commit_outcome == "after" else 503), reply.text
    assert db.execute(
        "select count(*) from shoppilot_ticket.escalation_decisions where escalation_id=%s", (target,),
    ).fetchone() == (0 if commit_outcome == "before" else 1,)
    if commit_outcome != "before":
        assert _post(admin_client, target, "approve", payload).json()["replayed"] is True
    assert finance.reserved() == (0 if commit_outcome == "before" else Decimal("50.01"))


def test_admin_approval_cannot_bypass_order_currency_mismatch(admin_client, finance):
    db = finance.db
    target, refund = finance.proposal()
    payload = _payload(db, target, reason="Attempt approval after order currency mismatch")
    # Simulate an existing pending USD decision whose underlying order is INR.
    db.execute("update public.orders set currency='INR' where id=%s", (finance.order,))
    try:
        response = _post(admin_client, target, "approve", payload)
        assert response.status_code == 409, response.text
        assert db.execute(
            "select disposition,reserved_amount from shoppilot_ticket.refund_decisions where id=%s",
            (refund,),
        ).fetchone() == ("pending_review", Decimal(0))
        assert finance.reserved() == Decimal(0)
    finally:
        db.execute("update public.orders set currency='USD' where id=%s", (finance.order,))
