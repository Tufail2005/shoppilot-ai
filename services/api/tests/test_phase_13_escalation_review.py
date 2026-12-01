"""Phase 13 Part 1 administrator escalation review regressions.

The module is deliberately tied to the marker-verified disposable stack: it
creates exactly a partition of fixture records and removes them again, so it
can also prove that reading changes no financial state.
"""

import os
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from app.main import app
from tests.conftest import ADMIN_DATABASE_URL, TEST_USERS

CUSTOMER_ID = TEST_USERS["customer"]
ADMIN_ID = TEST_USERS["admin"]


@pytest.fixture(scope="module")
def admin_db():
    marker = os.environ.get("TEST_STACK_ID", "")
    assert marker.startswith("shoppilot_phase610_"), "Use the disposable verification runner"
    with psycopg.connect(ADMIN_DATABASE_URL, autocommit=True) as conn:
        assert conn.execute(
            "select shobj_description(oid,'pg_database') from pg_database "
            "where datname=current_database()"
        ).fetchone()[0] == marker
        yield conn


class Fixtures:
    def __init__(self, conn):
        self.conn = conn
        self.created = {
            "orders": [], "tickets": [], "jobs": [], "escalations": [],
            "decisions": [], "policies": [], "ticket_messages": [],
            "conversations": [],
        }

    @property
    def db(self):
        return self.conn

    def order(self, total="100.00"):
        order = self.conn.execute(
            "insert into public.orders(customer_id,status,total) "
            "values (%s,'delivered',%s) returning id",
            (CUSTOMER_ID, total),
        ).fetchone()[0]
        self.created["orders"].append(order)
        return order

    def ticket(self, *, order_id=None, status="escalated"):
        ticket = self.conn.execute(
            "insert into public.tickets(customer_id,order_id,subject,status) "
            "values (%s,%s,'Phase 13 fixture',%s) returning id",
            (CUSTOMER_ID, order_id, status),
        ).fetchone()[0]
        self.created["tickets"].append(ticket)
        return ticket

    def job(self, ticket_id, *, generation=1, status="succeeded", outcome="escalated"):
        job = self.conn.execute(
            "insert into shoppilot_ticket.jobs("
            "ticket_id,generation,source,status,outcome,outcome_digest,"
            "failure_code,completed_at) values (%s,%s,'created',%s,%s,%s,%s,"
            "case when %s in ('succeeded','failed','cancelled') "
            "then clock_timestamp() end) returning id",
            (
                ticket_id, generation, status,
                outcome if status == "succeeded" else None,
                b"\x01" * 32 if status == "succeeded" else None,
                "provider_transport" if status in ("failed", "cancelled") else None,
                status,
            ),
        ).fetchone()[0]
        self.created["jobs"].append(job)
        return job

    def escalation(self, ticket_id, job_id, *, kind="verify_facts", proposal=None,
                   status="pending"):
        escalation = self.conn.execute(
            "insert into public.escalations(ticket_id,ticket_job_id,type,"
            "proposed_action,status,resolved_at) values (%s,%s,%s,%s,%s,"
            "case when %s='pending' then null else clock_timestamp() end) returning id",
            (
                ticket_id, job_id, kind,
                Jsonb(
                    proposal if proposal is not None else {
                        "reason": "unsupported_or_incomplete",
                        "required_decision": kind,
                    }
                ),
                status, status,
            ),
        ).fetchone()[0]
        self.created["escalations"].append(escalation)
        return escalation

    def ai_message(self, ticket_id, job_id, content="Please review this request."):
        message = self.conn.execute(
            "insert into public.ticket_messages(ticket_id,sender_type,content,"
            "ai_job_id) values (%s,'ai',%s,%s) returning id",
            (ticket_id, content, job_id),
        ).fetchone()[0]
        self.created["ticket_messages"].append(message)
        return message

    def refund(self, ticket_id, job_id, order_id, amount="100.00"):
        policy = self.conn.execute(
            "insert into shoppilot_ticket.return_policies("
            "origin,version,currency,effective_from,effective_until,timezone_name,"
            "window_days,eligible_status,scope,exclude_final_sale,"
            "require_condition,require_packaging,include_tax,include_shipping,"
            "auto_approval_limit,approval_ref,approval_digest) values ("
            "'synthetic',1,'USD',clock_timestamp()-interval '1 day',"
            "clock_timestamp()+interval '30 days','UTC',30,'delivered',"
            "'whole_order',true,false,false,false,false,50.00,'Phase 13 fixture',"
            "%s) returning id",
            (b"\x02" * 32,),
        ).fetchone()[0]
        self.created["policies"].append(policy)
        self.conn.execute(
            "insert into shoppilot_ticket.order_facts(order_id,revision,origin,"
            "source_ref,policy_id,purchased_at,currency,payment_state,payment_ref,"
            "settled_amount) values (%s,1,'synthetic','phase13-fixture',%s,"
            "clock_timestamp()-interval '10 days','USD','settled','fixture',%s)",
            (order_id, policy, amount),
        )
        message = self.ai_message(ticket_id, job_id, "Refund needs a human decision.")
        decision = self.conn.execute(
            "insert into shoppilot_ticket.refund_decisions(ticket_id,job_id,"
            "order_id,facts_revision,policy_id,confirmation_message_id,"
            "calculated_amount,disposition,reason) values ("
            "%s,%s,%s,1,%s,%s,%s,'pending_review','above_limit') returning id",
            (ticket_id, job_id, order_id, policy, message, amount),
        ).fetchone()[0]
        self.created["decisions"].append(decision)
        return decision

    def conversation(self):
        conversation = self.conn.execute(
            "insert into public.conversations(user_id) values (%s) returning id",
            (CUSTOMER_ID,),
        ).fetchone()[0]
        self.created["conversations"].append(conversation)
        return conversation

    def cleanup(self):
        db = self.conn
        if self.created["escalations"]:
            db.execute("delete from public.escalations where id = any(%s)",
                       (self.created["escalations"],))
        if self.created["decisions"]:
            db.execute("delete from shoppilot_ticket.refund_decisions where id = any(%s)",
                       (self.created["decisions"],))
        if self.created["ticket_messages"]:
            db.execute("delete from public.ticket_messages where id = any(%s)",
                       (self.created["ticket_messages"],))
        if self.created["jobs"]:
            db.execute("delete from shoppilot_ticket.jobs where id = any(%s)",
                       (self.created["jobs"],))
        if self.created["orders"]:
            db.execute("alter table shoppilot_ticket.order_facts disable trigger order_facts_immutable")
            db.execute("delete from shoppilot_ticket.order_facts where order_id = any(%s)",
                       (self.created["orders"],))
            db.execute("alter table shoppilot_ticket.order_facts enable trigger order_facts_immutable")
        if self.created["policies"]:
            db.execute(
                "alter table shoppilot_ticket.return_policies disable trigger return_policies_immutable"
            )
            db.execute("delete from shoppilot_ticket.return_policies where id = any(%s)",
                       (self.created["policies"],))
            db.execute(
                "alter table shoppilot_ticket.return_policies enable trigger return_policies_immutable"
            )
        if self.created["tickets"]:
            db.execute("delete from public.tickets where id = any(%s)",
                       (self.created["tickets"],))
        if self.created["orders"]:
            db.execute("delete from public.orders where id = any(%s)",
                       (self.created["orders"],))
        if self.created["conversations"]:
            db.execute("delete from public.conversations where id = any(%s)",
                       (self.created["conversations"],))
        self.created = {key: [] for key in self.created}


@pytest.fixture
def fixtures(admin_db):
    partition = Fixtures(admin_db)
    try:
        yield partition
    finally:
        partition.cleanup()


def _set_gate(db, *, enabled):
    marker = os.environ["TEST_STACK_ID"]
    active = db.execute(
        "select exists(select 1 from shoppilot_ticket.synthetic_activation "
        "where singleton)", ()
    ).fetchone()[0]
    if enabled and not active:
        db.execute(
            "select shoppilot_ticket.enable_synthetic(%s,'Phase 13 fixture')",
            (marker,),
        )
    if not enabled and active:
        db.execute("delete from shoppilot_ticket.synthetic_activation where singleton")
    return active


@pytest.fixture
def gate_on(admin_db):
    was_enabled = _set_gate(admin_db, enabled=True)
    try:
        yield
    finally:
        if not was_enabled:
            admin_db.execute(
                "delete from shoppilot_ticket.synthetic_activation where singleton"
            )
            admin_db.execute(
                "delete from public.audit_logs where metadata->>'environment_marker'=%s",
                (os.environ["TEST_STACK_ID"],),
            )


@pytest.fixture
def gate_off(admin_db):
    _set_gate(admin_db, enabled=False)
    try:
        yield
    finally:
        admin_db.execute(
            "delete from public.audit_logs where metadata->>'environment_marker'=%s",
            (os.environ["TEST_STACK_ID"],),
        )


FORBIDDEN_KEYS = {
    "proposed_action", "claim_token", "claimed_by", "lease_expires_at",
    "attempt_started_at", "payment_ref", "ledger_ref", "source_ref",
    "approval_ref", "approval_digest", "delivery_event_ref", "inspection_ref",
    "return_history_ref", "customer_id",
}


def _walk(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


def _assert_clean(payload):
    assert not (FORBIDDEN_KEYS & set(_walk(payload)))


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


def test_anonymous_request_is_401(client):
    assert client.get("/admin/escalations").status_code == 401


def test_customer_and_demoted_agent_are_403(customer_client, demoted_agent_client):
    assert customer_client.get("/admin/escalations").status_code == 403
    assert demoted_agent_client.get("/admin/escalations").status_code == 403


def test_unknown_profile_is_403(unknown_user_client):
    assert unknown_user_client.get("/admin/escalations").status_code == 403


def test_role_revocation_applies_at_the_request_boundary(admin_db, admin_client, client):
    admin_db.execute("update public.profiles set role='customer' where id=%s", (ADMIN_ID,))
    try:
        assert admin_client.get("/admin/escalations").status_code == 403
    finally:
        admin_db.execute("update public.profiles set role='admin' where id=%s", (ADMIN_ID,))
    assert admin_client.get("/admin/escalations").status_code == 200


# ---------------------------------------------------------------------------
# List and detail projections
# ---------------------------------------------------------------------------


def test_admin_queue_and_detail_are_sanitized(admin_client, fixtures):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    fixtures.ai_message(ticket, job)
    escalation = fixtures.escalation(
        ticket, job,
        proposal={
            "reason": "unsupported_or_incomplete",
            "order_id": str(order),
            "required_decision": "verify_facts",
        },
    )

    listed = admin_client.get("/admin/escalations")
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "no-store"
    payload = listed.json()
    assert {"items", "total", "limit", "offset"} == set(payload)
    item = next(row for row in payload["items"] if row["id"] == str(escalation))
    assert item["review_state"] == "actionable"
    assert item["actions"] == ["reject"]
    assert item["ticket_id"] == str(ticket)

    detail = admin_client.get(f"/admin/escalations/{escalation}")
    assert detail.status_code == 200
    body = detail.json()
    _assert_clean(body)
    assert body["scope"] == "ticket"
    assert body["proposal"]["required_decision"] == "verify_facts"
    assert body["proposal"]["order_id"] == str(order)
    assert len(body["proposal"]["fingerprint"]) == 64
    assert body["review"] == {
        "state": "actionable",
        "actions": ["reject"],
        "financial_execution_available": False,
        "financial_mode_enabled": False,
    }
    assert body["message"]["content"] == "Please review this request."
    assert body["refund"] is None


def test_missing_and_malformed_ids_are_not_disclosed(admin_client, fixtures):
    assert admin_client.get(f"/admin/escalations/{uuid.uuid4()}").status_code == 404
    assert admin_client.get("/admin/escalations/not-a-uuid").status_code == 422


def test_pagination_is_bounded_and_stable(admin_client, fixtures):
    created = []
    for _ in range(3):
        order = fixtures.order()
        ticket = fixtures.ticket(order_id=order)
        job = fixtures.job(ticket)
        created.append(fixtures.escalation(ticket, job))

    first = admin_client.get("/admin/escalations", params={"limit": 2}).json()
    second = admin_client.get(
        "/admin/escalations", params={"limit": 2, "offset": 2}
    ).json()
    assert first["limit"] == 2 and first["offset"] == 0
    assert first["total"] >= 3
    page_ids = [row["id"] for row in first["items"]]
    assert len(page_ids) == 2
    assert set(page_ids).isdisjoint(row["id"] for row in second["items"])
    again = admin_client.get("/admin/escalations", params={"limit": 2}).json()
    assert [row["id"] for row in again["items"]] == page_ids


@pytest.mark.parametrize(
    "params",
    [
        {"status": "bogus"}, {"type": "bogus"}, {"limit": 0}, {"limit": 51},
        {"offset": -1},
    ],
)
def test_invalid_filters_are_422(admin_client, params):
    assert admin_client.get("/admin/escalations", params=params).status_code == 422


def test_closed_status_filter_accepts_superseded(admin_client):
    response = admin_client.get("/admin/escalations", params={"status": "superseded"})
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Actionability
# ---------------------------------------------------------------------------


def _state(admin_client, escalation):
    body = admin_client.get(f"/admin/escalations/{escalation}").json()
    return body["review"]["state"], body["review"]["actions"]


def test_legacy_conversation_escalation_is_readable_but_inert(admin_client, fixtures):
    conversation = fixtures.conversation()
    escalation = fixtures.db.execute(
        "insert into public.escalations(conversation_id,type,proposed_action) "
        "values (%s,'verify_facts','{}'::jsonb) returning id", (conversation,),
    ).fetchone()[0]
    fixtures.created["escalations"].append(escalation)

    listed = admin_client.get("/admin/escalations", params={"limit": 50}).json()
    assert str(escalation) not in {row["id"] for row in listed["items"]}
    detail = admin_client.get(f"/admin/escalations/{escalation}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["scope"] == "conversation"
    assert body["review"]["state"] == "legacy"
    assert body["review"]["actions"] == []
    assert body["ticket"] is None and body["refund"] is None and body["job"] is None


def test_malformed_proposal_is_invalid_and_sanitized(admin_client, fixtures):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    escalation = fixtures.escalation(
        ticket, job, proposal=None, status="pending",
    )
    fixtures.db.execute(
        "update public.escalations set proposed_action=%s where id=%s",
        (Jsonb(["not", "an", "object"]), escalation),
    )
    assert _state(admin_client, escalation) == ("invalid", [])
    body = admin_client.get(f"/admin/escalations/{escalation}").json()
    assert body["proposal"]["reason"] is None
    _assert_clean(body)


def test_mismatched_order_in_proposal_is_invalid(admin_client, fixtures):
    order = fixtures.order()
    other = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    escalation = fixtures.escalation(
        ticket, job,
        proposal={
            "reason": "unsupported_or_incomplete",
            "order_id": str(other),
            "required_decision": "verify_facts",
        },
    )
    assert _state(admin_client, escalation) == ("invalid", [])
    body = admin_client.get(f"/admin/escalations/{escalation}").json()
    assert body["proposal"]["order_id"] is None
    assert body["order"]["id"] == str(order)


def test_superseded_job_generation_is_stale(admin_client, fixtures):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket, generation=1)
    escalation = fixtures.escalation(ticket, job)
    fixtures.job(ticket, generation=2, status="cancelled")
    assert _state(admin_client, escalation) == ("stale", [])


def test_cancelled_job_is_stale(admin_client, fixtures):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket, status="cancelled")
    escalation = fixtures.escalation(ticket, job)
    assert _state(admin_client, escalation) == ("stale", [])


def test_ticket_assignment_change_is_stale(admin_client, fixtures):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    escalation = fixtures.escalation(ticket, job)
    fixtures.db.execute(
        "update public.tickets set assigned_to_type='admin',assigned_admin_id=%s "
        "where id=%s", (ADMIN_ID, ticket),
    )
    assert _state(admin_client, escalation) == ("stale", [])


def test_terminal_escalation_has_no_actions(admin_client, fixtures):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    escalation = fixtures.escalation(ticket, job, status="approved")
    assert _state(admin_client, escalation) == ("terminal", [])


def test_refund_projection_and_gate(admin_client, fixtures, gate_on):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    decision = fixtures.refund(ticket, job, order)
    escalation = fixtures.escalation(
        ticket, job, kind="refund_decision",
        proposal={
            "reason": "above_limit",
            "order_id": str(order),
            "required_decision": "refund_decision",
        },
    )
    body = admin_client.get(f"/admin/escalations/{escalation}").json()
    assert body["review"]["state"] == "actionable"
    assert body["review"]["actions"] == ["approve", "reject"]
    assert body["review"]["financial_execution_available"] is True
    assert body["refund"]["decision_id"] == str(decision)
    assert body["refund"]["disposition"] == "pending_review"
    assert body["refund"]["reserved_amount"] == "0.00"
    assert body["refund"]["calculated_amount"] == "100.00"
    assert body["refund"]["settlement"] == "not_settled"
    assert body["refund"]["currency"] == "USD"
    assert body["refund"]["policy_version"] == 1
    _assert_clean(body)


def test_refund_can_only_be_rejected_when_gate_disabled(admin_client, fixtures, gate_off):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    fixtures.refund(ticket, job, order)
    escalation = fixtures.escalation(
        ticket, job, kind="refund_decision",
        proposal={
            "reason": "above_limit",
            "order_id": str(order),
            "required_decision": "refund_decision",
        },
    )
    body = admin_client.get(f"/admin/escalations/{escalation}").json()
    assert body["review"]["state"] == "actionable"
    assert body["review"]["actions"] == ["reject"]
    assert body["review"]["financial_execution_available"] is False
    assert body["refund"] is not None


def test_fingerprint_binds_material_state_and_reads_change_nothing(
    admin_client, fixtures, gate_on
):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    decision = fixtures.refund(ticket, job, order)
    escalation = fixtures.escalation(
        ticket, job, kind="refund_decision",
        proposal={
            "reason": "above_limit",
            "order_id": str(order),
            "required_decision": "refund_decision",
        },
    )
    before = admin_client.get(f"/admin/escalations/{escalation}").json()
    snapshot = fixtures.db.execute(
        "select to_jsonb(d)::text from shoppilot_ticket.refund_decisions d where id=%s",
        (decision,),
    ).fetchone()[0]

    assert admin_client.get(f"/admin/escalations/{escalation}").json() == before
    fixtures.db.execute(
        "update public.tickets set assigned_to_type='admin',assigned_admin_id=%s "
        "where id=%s", (ADMIN_ID, ticket),
    )
    after = admin_client.get(f"/admin/escalations/{escalation}").json()
    assert after["proposal"]["fingerprint"] != before["proposal"]["fingerprint"]
    assert after["review"]["state"] == "stale"
    assert fixtures.db.execute(
        "select to_jsonb(d)::text from shoppilot_ticket.refund_decisions d where id=%s",
        (decision,),
    ).fetchone()[0] == snapshot


# ---------------------------------------------------------------------------
# Schema, privileges and the absent mutation surface
# ---------------------------------------------------------------------------


def test_schema_contract(admin_db):
    labels = {row[0] for row in admin_db.execute(
        "select unnest(enum_range(null::public.escalation_status))::text"
    )}
    assert labels == {"pending", "approved", "rejected", "acknowledged", "superseded", "resolved"}
    definition = admin_db.execute(
        "select indexdef from pg_indexes where indexname='escalations_admin_queue'"
    ).fetchone()[0]
    assert definition.endswith(
        "WHERE (ticket_id IS NOT NULL)"
    ) and "created_at DESC" in definition
    assert admin_db.execute(
        "select count(*) from information_schema.columns "
        "where table_schema='public' and table_name='escalations' "
        "and column_name in ('version','updated_at')"
    ).fetchone()[0] == 0
    rows = admin_db.execute(
        """
        select p.proname, p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner),
               array(select coalesce(r.rolname,'PUBLIC')
                     from aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                     left join pg_roles r on r.oid=a.grantee
                     where a.privilege_type='EXECUTE' order by 1)
        from pg_proc p where p.pronamespace='shoppilot_ticket'::regnamespace
          and p.proname in ('escalation_review_facts','admin_escalation_queue')
        order by 1
        """
    ).fetchall()
    assert rows == [
        (name, True, ['search_path=""'], "postgres", ["postgres", "shoppilot_api"])
        for name in ("admin_escalation_queue", "escalation_review_facts")
    ]


def test_application_role_can_read_only_through_the_projections(admin_db):
    assert not admin_db.execute(
        "select has_table_privilege('shoppilot_api','public.escalations',"
        "'SELECT,INSERT,UPDATE,DELETE')"
    ).fetchone()[0]
    for function in (
        "shoppilot_ticket.escalation_review_facts(uuid)",
        "shoppilot_ticket.admin_escalation_queue(text,text,integer,integer)",
    ):
        assert admin_db.execute(
            "select has_function_privilege('shoppilot_api',%s,'EXECUTE')",
            (function,),
        ).fetchone()[0]


def test_worker_holds_no_review_privilege(admin_db):
    password = uuid.uuid4().hex
    admin_db.execute(
        sql.SQL("alter role shoppilot_ticket_worker password {}").format(
            sql.Literal(password)
        )
    )
    dsn = make_conninfo(
        ADMIN_DATABASE_URL, user="shoppilot_ticket_worker", password=password
    )
    with psycopg.connect(dsn) as worker:
        assert not worker.execute(
            "select has_table_privilege('public.escalations','SELECT')"
        ).fetchone()[0]
        for function in (
            "shoppilot_ticket.escalation_review_facts(uuid)",
            "shoppilot_ticket.admin_escalation_queue(text,text,integer,integer)",
        ):
            assert not worker.execute(
                "select has_function_privilege(%s,'EXECUTE')", (function,)
            ).fetchone()[0]


def test_only_supported_escalation_routes_exist():
    schema = app.openapi()
    paths = {
        path: sorted(method.upper() for method in operations)
        for path, operations in schema["paths"].items()
        if path.startswith("/admin/escalations")
    }
    assert paths == {
        "/admin/escalations": ["GET"],
        "/admin/escalations/{escalation_id}": ["GET"],
        "/admin/escalations/{escalation_id}/approve": ["POST"],
        "/admin/escalations/{escalation_id}/reject": ["POST"],
        "/admin/escalations/{escalation_id}/acknowledge": ["POST"],
    }


def test_reads_never_settle_or_reserve(admin_db, admin_client, fixtures):
    order = fixtures.order()
    ticket = fixtures.ticket(order_id=order)
    job = fixtures.job(ticket)
    decision = fixtures.refund(ticket, job, order)
    escalation = fixtures.escalation(
        ticket, job, kind="refund_decision",
        proposal={
            "reason": "above_limit",
            "order_id": str(order),
            "required_decision": "refund_decision",
        },
    )
    assert admin_client.get(f"/admin/escalations/{escalation}").status_code == 200
    statuses = admin_db.execute(
        "select disposition, reserved_amount = 0, settlement from "
        "shoppilot_ticket.refund_decisions where id=%s", (decision,),
    ).fetchone()
    assert statuses == ("pending_review", True, "not_settled")

