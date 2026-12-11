import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.test_phase_12_queue import CUSTOMER_ID, queue_db


def test_synthetic_activation_policy_and_current_facts(queue_db):
    admin, _ = queue_db
    with admin.transaction(force_rollback=True):
        assert admin.execute("select shoppilot_ticket.synthetic_enabled()").fetchone() == (False,)
        admin.execute(
            "select shoppilot_ticket.enable_synthetic(%s,'Synthetic policy approved for Phase 12')",
            (os.environ["TEST_STACK_ID"],),
        )
        assert admin.execute("select shoppilot_ticket.synthetic_enabled()").fetchone() == (True,)
        policy = admin.execute("select shoppilot_ticket.publish_policy(%s)", (Jsonb({
            "origin": "synthetic", "version": 1, "currency": "USD", "timezone_name": "UTC",
            "effective_from": "2025-01-01T00:00:00Z", "effective_until": "2026-01-01T00:00:00Z",
            "window_days": 30, "eligible_status": "delivered", "scope": "whole_order",
            "exclude_final_sale": True, "require_condition": True, "require_packaging": True,
            "include_tax": True, "include_shipping": False, "auto_approval_limit": "50.00",
            "approval_ref": "phase-12-synthetic-demo", "approval_digest": "\\x" + "ab" * 32,
        }),)).fetchone()[0]
        order_id = admin.execute(
            "insert into public.orders(customer_id,status,total) values(%s,'delivered',55.00) returning id",
            (CUSTOMER_ID,),
        ).fetchone()[0]
        product_id = admin.execute(
            "insert into public.products(sku,name,price) values('P12-USD','Synthetic item',99.00) returning id"
        ).fetchone()[0]
        admin.execute(
            "insert into public.order_items(order_id,product_id,quantity,price) values(%s,%s,1,49.00)",
            (order_id, product_id),
        )
        identity = admin.execute(
            "select shoppilot_ticket.order_items_identity(%s)", (order_id,),
        ).fetchone()[0]
        assert admin.execute(
            "select shoppilot_ticket.evaluate_return_refund(%s,'2025-06-01T00:00:00Z')->>'eligibility'",
            (order_id,),
        ).fetchone()[0] == "undetermined"
        payload = {
            "origin": "synthetic", "revision": 1, "source_ref": "order-fixture-r1",
            "policy_id": str(policy), "purchased_at": "2025-05-31T12:00:00Z",
            "delivered_at": "2025-06-01T23:59:00Z", "delivery_source": "synthetic",
            "delivery_event_ref": "delivery-fixture", "item_count": identity["count"],
            "item_digest": "\\x" + identity["digest"], "any_final_sale": False,
            "condition_ok": True, "packaging_ok": True, "inspection_ref": "inspection-fixture",
            "prior_return_count": 0, "return_history_ref": "return-fixture",
            "currency": "USD", "payment_state": "settled", "payment_ref": "payment-fixture",
            "settled_amount": "55.00", "gross_merchandise": "49.00", "discount": "1.00",
            "tax": "2.00", "shipping": "5.00", "completed_external_refunds": "0.00",
            "external_reservations": "0.00", "ledger_ref": "ledger-fixture",
            "ledger_complete_at": "2025-07-01T20:00:00Z",
        }
        assert admin.execute(
            "select shoppilot_ticket.append_order_facts(%s,%s)", (order_id, Jsonb(payload)),
        ).fetchone()[0] == 1

        def evaluate(at):
            return admin.execute(
                "select shoppilot_ticket.evaluate_return_refund(%s,%s)", (order_id, at),
            ).fetchone()[0]

        day_30 = evaluate("2025-07-01T23:59:59Z")
        assert day_30["eligibility"] == "eligible"
        assert Decimal(day_30["amount"]) == Decimal(day_30["approval_limit"]) == Decimal("50.00")
        assert evaluate("2025-07-02T00:00:00Z")["reason"] == "outside_window"
        assert evaluate("2025-06-01T23:58:59Z")["reason"] == "invalid_delivery"
        assert admin.execute(
            "select shoppilot_ticket.append_order_facts(%s,%s)", (
                order_id, Jsonb(payload | {"revision": 2, "source_ref": "order-fixture-r2", "conflicting": True}),
            ),
        ).fetchone()[0] == 2
        revised = evaluate("2025-07-01T23:59:59Z")
        assert revised["eligibility"] == "undetermined" and revised["reason"] == "conflicting_facts"
        assert admin.execute(
            "select shoppilot_ticket.append_order_facts(%s,%s)", (
                order_id, Jsonb(payload | {"revision": 3, "source_ref": "order-fixture-r3",
                    "discount": "0.99", "settled_amount": "55.01"}),
            ),
        ).fetchone()[0] == 3
        above = evaluate("2025-07-01T23:59:59Z")
        assert Decimal(above["amount"]) == Decimal("50.01") > Decimal(above["approval_limit"])
        assert admin.execute(
            "select shoppilot_ticket.append_order_facts(%s,%s)", (
                order_id,Jsonb(payload | {"revision":4,"source_ref":"order-fixture-r4","settled_amount":"invalid"}),
            ),
        ).fetchone()[0] == 4
        invalid = evaluate("2025-07-01T23:59:59Z")
        assert invalid["eligibility"] == "undetermined" and invalid["facts_revision"] == 4


def seed_current_order(admin,gross,*,customer_id=CUSTOMER_ID, shared_policy_and_product=None, discount="0"):
    now = admin.execute("select clock_timestamp()").fetchone()[0]
    if shared_policy_and_product is None:
        admin.execute(
            "select shoppilot_ticket.enable_synthetic(%s,'Approved fixture')",(os.environ["TEST_STACK_ID"],),
        )
        policy = admin.execute("select shoppilot_ticket.publish_policy(%s)", (Jsonb({
            "origin": "synthetic", "version": 1, "currency": "USD", "timezone_name": "UTC",
            "effective_from": (now-timedelta(days=15)).isoformat(),
            "effective_until": (now+timedelta(days=15)).isoformat(),
            "window_days": 30, "eligible_status": "delivered", "scope": "whole_order",
            "exclude_final_sale": True, "require_condition": True, "require_packaging": True,
            "include_tax": True, "include_shipping": False, "auto_approval_limit": "50.00",
            "approval_ref": "phase-12-synthetic-demo", "approval_digest": "\\x" + "ab" * 32,
        }),)).fetchone()[0]
        product = admin.execute(
            "insert into public.products(sku,name,price) values('P12-USD','Synthetic item',99) returning id"
        ).fetchone()[0]
    else:
        policy, product = shared_policy_and_product
    order = admin.execute(
            "insert into public.orders(customer_id,status) values(%s,'delivered') returning id", (customer_id,),
    ).fetchone()[0]
    admin.execute("insert into public.order_items(order_id,product_id,quantity,price) values(%s,%s,1,%s)",
                  (order,product,Decimal(gross)))
    identity = admin.execute("select shoppilot_ticket.order_items_identity(%s)",(order,)).fetchone()[0]
    facts = {
            "origin": "synthetic", "revision": 1, "source_ref": "fixture",
            "policy_id": str(policy), "purchased_at": (now-timedelta(days=3)).isoformat(),
            "delivered_at": (now-timedelta(days=1)).isoformat(), "delivery_source": "synthetic",
            "delivery_event_ref": "carrier-fixture", "item_count": 1, "item_digest": "\\x"+identity["digest"],
            "any_final_sale": False, "condition_ok": True, "packaging_ok": True, "inspection_ref": "inspection",
            "prior_return_count": 0, "return_history_ref": "return-fixture", "currency": "USD",
             "payment_state": "settled", "payment_ref": "charge-fixture",
             "settled_amount": str(Decimal(gross) - Decimal(discount)),
             "gross_merchandise": gross, "discount": discount, "tax": "0", "shipping": "0",
            "completed_external_refunds": "0", "external_reservations": "0",
            "ledger_complete_at": now.isoformat(), "ledger_ref": "ledger-fixture",
    }
    admin.execute("select shoppilot_ticket.append_order_facts(%s,%s)",(order,Jsonb(facts)))
    return order,product,policy,facts

def enqueue_refund_ticket(admin,order,subject,*,customer_id=CUSTOMER_ID):
    ticket = admin.execute("insert into public.tickets(customer_id,order_id,subject) values(%s,%s,%s) returning id",
                           (customer_id,order,subject)).fetchone()[0]
    admin.execute("select shoppilot_ticket.schedule_existing(%s,'historical',null,false)",(ticket,))
    return ticket

def refund_claim(conn):
    claim = conn.execute("select shoppilot_ticket.claim(%s)",(uuid4(),)).fetchone()[0]
    params = (claim["id"],claim["token"])
    assert conn.execute("select shoppilot_ticket.start(%s,%s)",params).fetchone()[0]
    facts = conn.execute("select shoppilot_ticket.read_return_facts(%s,%s)",params).fetchone()[0]
    return (*params,Jsonb({"route":"refund_request","evidence":facts}))

def complete_refund(conn,params):
    return conn.execute("select shoppilot_ticket.complete(%s,%s,%s)",params).fetchone()[0]

def confirm_refund(admin,ticket,prompt,*,customer_id=CUSTOMER_ID):
    return admin.execute("select shoppilot_ticket.submit_reply(%s,%s,%s,%s,%s,null,true)",
        (customer_id,ticket,uuid4(),prompt,"I confirm the full-order refund request"),
    ).fetchone()[0]

@pytest.mark.parametrize(("gross","decision","reserved"),[
    ("50.00","internally_approved","50.00"),("50.01","pending_review","0"),
])
def test_explicit_synthetic_confirmation_required_for_decision(queue_db,gross,decision,reserved):
    admin,_ = queue_db
    with admin.transaction(force_rollback=True):
        order,_,_,_ = seed_current_order(admin,gross)
        enqueue_refund_ticket(admin,order,"How much could I get back for my order?")
        wrong = complete_refund(admin,refund_claim(admin))
        assert wrong["status"] == "escalated" and wrong["refund_decision_id"] is None
        ticket = enqueue_refund_ticket(admin,order,"I request a full refund for my linked order")
        clarification = complete_refund(admin,refund_claim(admin))
        assert clarification["status"] == "waiting_customer" and clarification["refund_decision_id"] is None
        reply = confirm_refund(admin,ticket,clarification["message_id"])
        assert reply["sender_type"] == "customer"
        final = complete_refund(admin,refund_claim(admin))
        assert final["status"] == "escalated" and final["refund_decision_id"] is not None
        stored = admin.execute(
            "select disposition,reserved_amount,settlement from shoppilot_ticket.refund_decisions",
        ).fetchall()
        assert stored == [(decision,Decimal(reserved),"not_settled")]


@pytest.mark.parametrize("import_first",[False,True])
def test_order_lock_serializes_reservations_and_fact_import(queue_db,import_first):
    admin,dsn = queue_db
    order,product,policy,facts = seed_current_order(admin,"50.00")
    tickets = []
    try:
        prompts = []
        for _ in range(1 if import_first else 2):
            ticket = enqueue_refund_ticket(admin,order,"I request a full refund for my linked order")
            tickets.append(ticket)
            prompt = complete_refund(admin,refund_claim(admin))
            prompts.append(prompt["message_id"])
        for ticket, prompt in zip(tickets,prompts,strict=True):
            assert confirm_refund(admin,ticket,prompt)["sender_type"] == "customer"

        def prepare():
            with psycopg.connect(dsn,autocommit=True) as worker:
                return refund_claim(worker)

        first = prepare()
        second = None if import_first else prepare()
        ready = Barrier(2,timeout=5)

        def publish(params):
            with psycopg.connect(dsn,connect_timeout=5,options="-c lock_timeout=4000") as worker:
                ready.wait()
                return complete_refund(worker,params)

        with ThreadPoolExecutor(max_workers=2) as executor:
            if import_first:
                with admin.transaction():
                    assert admin.execute("select shoppilot_ticket.append_order_facts(%s,%s)",(order,Jsonb(
                        facts | {"revision":2,"source_ref":"fixture-corrected","conflicting":True}
                    ))).fetchone()[0] == 2
                    publication = executor.submit(publish,first)
                    ready.wait()
                assert publication.result(timeout=5) == {"error":"evidence_changed"}
            else:
                results = list(executor.map(publish,(first,second)))
                assert sum(result=={"error":"evidence_changed"} for result in results) == 1
                assert sum(bool(result.get("refund_decision_id")) for result in results) == 1
        assert admin.execute("select coalesce(sum(reserved_amount),0) from shoppilot_ticket.refund_decisions "
                             "where order_id=%s",(order,)).fetchone()[0] == Decimal(0 if import_first else 50)
    finally:
        # These are committed synthetic fixtures in a marker-verified disposable
        # database. Business retention checks remain active during the test.
        with admin.transaction():
            admin.execute("delete from public.escalations where ticket_id=any(%s)",(tickets,))
            admin.execute("delete from shoppilot_ticket.refund_decisions where order_id=%s",(order,))
            admin.execute("delete from public.ticket_messages where ticket_id=any(%s) and in_reply_to_message_id is not null",
                          (tickets,))
            admin.execute("delete from public.ticket_messages where ticket_id=any(%s)",(tickets,))
            admin.execute("delete from shoppilot_ticket.jobs where ticket_id=any(%s) and generation>1",(tickets,))
            admin.execute("delete from shoppilot_ticket.jobs where ticket_id=any(%s)",(tickets,))
            admin.execute("delete from public.tickets where id=any(%s)",(tickets,))
            admin.execute("alter table shoppilot_ticket.order_facts disable trigger order_facts_immutable")
            admin.execute("delete from shoppilot_ticket.order_facts where order_id=%s",(order,))
            admin.execute("alter table shoppilot_ticket.order_facts enable trigger order_facts_immutable")
            admin.execute("alter table shoppilot_ticket.return_policies disable trigger return_policies_immutable")
            admin.execute("delete from shoppilot_ticket.return_policies where id=%s",(policy,))
            admin.execute("alter table shoppilot_ticket.return_policies enable trigger return_policies_immutable")
            admin.execute("delete from public.orders where id=%s",(order,))
            admin.execute("delete from public.products where id=%s",(product,))
            admin.execute("delete from shoppilot_ticket.synthetic_activation where singleton")
            admin.execute("delete from public.audit_logs where metadata->>'ticket_id'=any(%s) "
                          "or metadata->>'order_id'=%s or metadata->>'policy_id'=%s or metadata->>'environment_marker'=%s",
                          ([str(ticket) for ticket in tickets],str(order),str(policy),os.environ["TEST_STACK_ID"]))


def test_inr_order_rejected_under_usd_refund_policy(queue_db):
    admin, _ = queue_db
    with admin.transaction(force_rollback=True):
        now = admin.execute("select clock_timestamp()").fetchone()[0]
        admin.execute(
            "select shoppilot_ticket.enable_synthetic(%s,'Approved USD fixture')",
            (os.environ["TEST_STACK_ID"],),
        )
        policy = admin.execute("select shoppilot_ticket.publish_policy(%s)", (Jsonb({
            "origin": "synthetic", "version": 1, "currency": "USD", "timezone_name": "UTC",
            "effective_from": (now - timedelta(days=15)).isoformat(),
            "effective_until": (now + timedelta(days=15)).isoformat(),
            "window_days": 30, "eligible_status": "delivered", "scope": "whole_order",
            "exclude_final_sale": True, "require_condition": True, "require_packaging": True,
            "include_tax": True, "include_shipping": False, "auto_approval_limit": "50.00",
            "approval_ref": "phase-12-synthetic-demo", "approval_digest": "\\x" + "ab" * 32,
        }),)).fetchone()[0]
        product = admin.execute(
            "insert into public.products(sku,name,price,currency) "
            "values('P19-INR','INR Jacket',790.00,'INR') returning id"
        ).fetchone()[0]
        order = admin.execute(
            "insert into public.orders(customer_id,status,total,currency) "
            "values(%s,'delivered',790.00,'INR') returning id",
            (CUSTOMER_ID,),
        ).fetchone()[0]
        admin.execute(
            "insert into public.order_items(order_id,product_id,quantity,price) values(%s,%s,1,790.00)",
            (order, product),
        )
        identity = admin.execute("select shoppilot_ticket.order_items_identity(%s)", (order,)).fetchone()[0]
        admin.execute("select shoppilot_ticket.append_order_facts(%s,%s)", (order, Jsonb({
            "origin": "synthetic", "revision": 1, "source_ref": "inr-order-r1",
            "policy_id": str(policy), "purchased_at": (now - timedelta(days=3)).isoformat(),
            "delivered_at": (now - timedelta(days=1)).isoformat(), "delivery_source": "synthetic",
            "delivery_event_ref": "carrier-inr", "item_count": 1, "item_digest": "\\x" + identity["digest"],
            "any_final_sale": False, "condition_ok": True, "packaging_ok": True, "inspection_ref": "inspection-inr",
            "prior_return_count": 0, "return_history_ref": "return-inr", "currency": "INR",
        })))

        evaluated = admin.execute(
            "select shoppilot_ticket.evaluate_return_refund(%s,clock_timestamp())", (order,),
        ).fetchone()[0]
        assert evaluated["eligibility"] == "undetermined"
        assert evaluated["reason"] == "policy_scope_mismatch"
        assert evaluated["amount"] is None

        enqueue_refund_ticket(admin, order, "I request a full refund for my linked order")
        outcome = complete_refund(admin, refund_claim(admin))
        assert outcome["status"] == "escalated"
        assert outcome["refund_decision_id"] is None
        assert admin.execute(
            "select count(*) from shoppilot_ticket.refund_decisions where order_id=%s", (order,),
        ).fetchone()[0] == 0

        # Settled INR amounts are accepted by order_facts (T-25.1), while USD refund policy still rejects INR orders.
        admin.execute("select shoppilot_ticket.append_order_facts(%s,%s)", (order, Jsonb({
            "origin": "synthetic", "revision": 2, "source_ref": "inr-order-r2",
            "policy_id": str(policy), "purchased_at": (now - timedelta(days=3)).isoformat(),
            "delivered_at": (now - timedelta(days=1)).isoformat(), "delivery_source": "synthetic",
            "delivery_event_ref": "carrier-inr", "item_count": 1, "item_digest": "\\x" + identity["digest"],
            "any_final_sale": False, "condition_ok": True, "packaging_ok": True, "inspection_ref": "inspection-inr",
            "prior_return_count": 0, "return_history_ref": "return-inr", "currency": "INR",
            "payment_state": "settled", "payment_ref": "charge-inr", "settled_amount": "790.00",
            "gross_merchandise": "790.00", "discount": "0", "tax": "0", "shipping": "0",
            "completed_external_refunds": "0", "external_reservations": "0",
            "ledger_complete_at": now.isoformat(), "ledger_ref": "ledger-inr",
        })))
        evaluated_r2 = admin.execute(
            "select shoppilot_ticket.evaluate_return_refund(%s,clock_timestamp())", (order,),
        ).fetchone()[0]
        assert evaluated_r2["eligibility"] == "undetermined"
        assert evaluated_r2["reason"] == "policy_scope_mismatch"
        assert evaluated_r2["amount"] is None


def test_inr_order_with_usd_facts_and_usd_policy_is_rejected(queue_db):
    admin, _ = queue_db
    with admin.transaction(force_rollback=True):
        now = admin.execute("select clock_timestamp()").fetchone()[0]
        admin.execute(
            "select shoppilot_ticket.enable_synthetic(%s,'Approved USD fixture')",
            (os.environ["TEST_STACK_ID"],),
        )
        policy = admin.execute("select shoppilot_ticket.publish_policy(%s)", (Jsonb({
            "origin": "synthetic", "version": 1, "currency": "USD", "timezone_name": "UTC",
            "effective_from": (now - timedelta(days=15)).isoformat(),
            "effective_until": (now + timedelta(days=15)).isoformat(),
            "window_days": 30, "eligible_status": "delivered", "scope": "whole_order",
            "exclude_final_sale": True, "require_condition": True, "require_packaging": True,
            "include_tax": True, "include_shipping": False, "auto_approval_limit": "50.00",
            "approval_ref": "phase-12-synthetic-demo", "approval_digest": "\\x" + "ab" * 32,
        }),)).fetchone()[0]
        product = admin.execute(
            "insert into public.products(sku,name,price,currency) "
            "values('P19-INR-USD-FACTS','INR Shirt',199.90,'INR') returning id"
        ).fetchone()[0]
        order = admin.execute(
            "insert into public.orders(customer_id,status,total,currency) "
            "values(%s,'delivered',199.90,'INR') returning id",
            (CUSTOMER_ID,),
        ).fetchone()[0]
        admin.execute(
            "insert into public.order_items(order_id,product_id,quantity,price) values(%s,%s,1,199.90)",
            (order, product),
        )
        identity = admin.execute("select shoppilot_ticket.order_items_identity(%s)", (order,)).fetchone()[0]
        # Otherwise valid USD facts and USD policy attached to an authoritative INR order.
        admin.execute("select shoppilot_ticket.append_order_facts(%s,%s)", (order, Jsonb({
            "origin": "synthetic", "revision": 1, "source_ref": "inr-order-usd-facts-r1",
            "policy_id": str(policy), "purchased_at": (now - timedelta(days=3)).isoformat(),
            "delivered_at": (now - timedelta(days=1)).isoformat(), "delivery_source": "synthetic",
            "delivery_event_ref": "carrier-inr-usd", "item_count": 1, "item_digest": "\\x" + identity["digest"],
            "any_final_sale": False, "condition_ok": True, "packaging_ok": True, "inspection_ref": "inspection-inr-usd",
            "prior_return_count": 0, "return_history_ref": "return-inr-usd", "currency": "USD",
            "payment_state": "settled", "payment_ref": "charge-inr-usd", "settled_amount": "25.00",
            "gross_merchandise": "25.00", "discount": "0", "tax": "0", "shipping": "0",
            "completed_external_refunds": "0", "external_reservations": "0",
            "ledger_complete_at": now.isoformat(), "ledger_ref": "ledger-inr-usd",
        })))

        evaluated = admin.execute(
            "select shoppilot_ticket.evaluate_return_refund(%s,clock_timestamp())", (order,),
        ).fetchone()[0]
        assert evaluated["eligibility"] == "undetermined"
        assert evaluated["reason"] == "policy_scope_mismatch"
        assert evaluated["amount"] is None

        enqueue_refund_ticket(admin, order, "I request a full refund for my linked order")
        outcome = complete_refund(admin, refund_claim(admin))
        assert outcome["status"] == "escalated"
        assert outcome["refund_decision_id"] is None
        assert admin.execute(
            "select count(*) from shoppilot_ticket.refund_decisions where order_id=%s", (order,),
        ).fetchone()[0] == 0

        # Missing financial currency metadata on a USD order is also rejected for refund calculation.
        usd_order = admin.execute(
            "insert into public.orders(customer_id,status,total,currency) "
            "values(%s,'delivered',25.00,'USD') returning id",
            (CUSTOMER_ID,),
        ).fetchone()[0]
        admin.execute(
            "insert into public.order_items(order_id,product_id,quantity,price) values(%s,%s,1,25.00)",
            (usd_order, product),
        )
        usd_identity = admin.execute("select shoppilot_ticket.order_items_identity(%s)", (usd_order,)).fetchone()[0]
        admin.execute("select shoppilot_ticket.append_order_facts(%s,%s)", (usd_order, Jsonb({
            "origin": "synthetic", "revision": 1, "source_ref": "usd-order-null-currency-r1",
            "policy_id": str(policy), "purchased_at": (now - timedelta(days=3)).isoformat(),
            "delivered_at": (now - timedelta(days=1)).isoformat(), "delivery_source": "synthetic",
            "delivery_event_ref": "carrier-usd-null", "item_count": 1, "item_digest": "\\x" + usd_identity["digest"],
            "any_final_sale": False, "condition_ok": True, "packaging_ok": True, "inspection_ref": "inspection-usd-null",
            "prior_return_count": 0, "return_history_ref": "return-usd-null",
        })))
        missing_currency_eval = admin.execute(
            "select shoppilot_ticket.evaluate_return_refund(%s,clock_timestamp())", (usd_order,),
        ).fetchone()[0]
        assert missing_currency_eval["finance_reason"] == "unknown_financial_basis"
        assert missing_currency_eval["amount"] is None
