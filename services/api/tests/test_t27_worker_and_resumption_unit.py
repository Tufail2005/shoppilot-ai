"""Unit tests for T-27.2..T-27.5 TicketGraph, escalation evaluation, and worker fencing."""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4, uuid5

import pytest

from app.core.provider_concurrency import ProviderLimiters
from app.services import escalations as escalations_service
from app.services import ticket_graph
from app.services.ticket_context import TicketClaim


@pytest.mark.anyio
async def test_ticket_graph_cancellation_invokes_fenced_cancel_with_uuid5():
    claim = TicketClaim(id=uuid4(), token=uuid4(), attempt=1, queue_milliseconds=5)
    ticket_id = uuid4()
    customer_id = uuid4()
    order_id = uuid4()
    expected_key = str(uuid5(claim.id, "cancel_order"))

    calls = []

    async def fake_db_call(statement, *args):
        calls.append((statement, args))
        if "load_context" in statement:
            return {
                "ticket_id": ticket_id,
                "customer_id": customer_id,
                "order_id": order_id,
                "generation": 1,
                "subject": "Cancel my order",
                "description": "Please cancel my pending order",
                "reply": None,
                "reply_kind": None,
                "reviewed_knowledge": False,
                "round": 0,
                "work_scope": "standard",
            }
        if "read_linked_order" in statement:
            return {"id": str(order_id), "status": "confirmed"}
        if "execute_business_action" in statement:
            return {
                "ok": True,
                "action": "cancel_order",
                "order_id": str(order_id),
                "order_status": "refunded",
                "settlement": "settled",
                "settlement_ref": "sim_ref_123",
            }
        if "record_ticket_tool" in statement:
            return None
        raise AssertionError(f"Unexpected SQL: {statement}")

    db = SimpleNamespace(call=AsyncMock(side_effect=fake_db_call))
    generation = SimpleNamespace(generate_memory=MagicMock(return_value='{"issue":"cancellation"}'))
    embedding = SimpleNamespace(embed_query=MagicMock())
    limiters = ProviderLimiters(
        embedding_limit=1, generation_limit=1, rag_wait_seconds=1, ingestion_wait_seconds=1
    )
    try:
        work = ticket_graph.Investigation(
            database=db,
            claim=claim,
            generation=generation,
            embedding=embedding,
            limiters=limiters,
            deadline=9999999999.0,
        )
        graph = ticket_graph.compile_graph()
        result = await graph.ainvoke({}, context=work)
    finally:
        await limiters.aclose()

    candidate = result["candidate"]
    assert candidate.route == "cancellation"
    assert candidate.evidence["order_status"] == "refunded"
    assert candidate.evidence["settlement"] == "settled"
    assert work.provider_calls == 1
    assert set(work.stage_timings_ms) >= {"context_load", "categorization", "investigate"}
    exec_calls = [c for c in calls if "execute_business_action" in c[0]]
    assert len(exec_calls) == 1
    assert exec_calls[0][1][2] == expected_key


@pytest.mark.anyio
async def test_ticket_graph_nonfinancial_scope_blocks_business_execution():
    claim = TicketClaim(id=uuid4(), token=uuid4(), attempt=1, queue_milliseconds=5)
    ticket_id = uuid4()
    customer_id = uuid4()
    order_id = uuid4()
    calls = []

    async def fake_db_call(statement, *args):
        calls.append(statement)
        if "load_context" in statement:
            return {
                "ticket_id": ticket_id,
                "customer_id": customer_id,
                "order_id": order_id,
                "generation": 1,
                "subject": "Cancel my order",
                "description": "Please cancel",
                "reply": None,
                "reply_kind": None,
                "reviewed_knowledge": False,
                "round": 0,
                "work_scope": "nonfinancial",
            }
        raise AssertionError(f"Unexpected SQL: {statement}")

    db = SimpleNamespace(call=AsyncMock(side_effect=fake_db_call))
    generation = SimpleNamespace(generate_memory=MagicMock(return_value='{"issue":"cancellation"}'))
    embedding = SimpleNamespace(embed_query=MagicMock())
    limiters = ProviderLimiters(
        embedding_limit=1, generation_limit=1, rag_wait_seconds=1, ingestion_wait_seconds=1
    )
    try:
        work = ticket_graph.Investigation(
            database=db,
            claim=claim,
            generation=generation,
            embedding=embedding,
            limiters=limiters,
            deadline=9999999999.0,
        )
        graph = ticket_graph.compile_graph()
        result = await graph.ainvoke({}, context=work)
    finally:
        await limiters.aclose()

    assert result["candidate"].route == "cancellation"
    assert result["candidate"].evidence is None
    assert not any("execute_business_action" in stmt for stmt in calls)


def test_evaluate_review_accepts_inr_ticket_commerce_escalations():
    ticket_id = uuid4()
    job_id = uuid4()
    order_id = uuid4()
    decision_id = uuid4()
    facts = {
        "scope": "ticket",
        "type": "refund_decision",
        "status": "pending",
        "proposal_is_object": True,
        "proposal_bytes": 120,
        "proposed_required_decision": "refund_decision",
        "proposed_reason": "above_limit",
        "proposed_order_id": str(order_id),
        "ticket_id": str(ticket_id),
        "ticket_job_id": str(job_id),
        "ticket_order_id": str(order_id),
        "ticket_assigned_to_type": "ai",
        "ticket_status": "escalated",
        "job_status": "succeeded",
        "job_outcome": "escalated",
        "latest_generation": 1,
        "job_generation": 1,
        "decision_id": str(decision_id),
        "decision_source_type": "order_cancellation",
        "decision_ticket_id": str(ticket_id),
        "decision_job_id": str(job_id),
        "decision_order_id": str(order_id),
        "decision_currency": "INR",
        "decision_disposition": "pending_review",
        "settlement": "not_settled",
        "calculated_amount": "1200.00",
        "reserved_amount": "0.00",
        "order_status": "cancelled",
        "financial_mode_enabled": False,
    }
    review = escalations_service.evaluate_review(facts)
    assert review["state"] == "actionable"
    assert review["actions"] == ["approve"]
    assert review["financial_execution_available"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    "classified_issue,subject,description",
    [
        ("order_inquiry", "How do I cancel an order?", "Just asking about the cancellation process"),
        ("policy_question", "Cancellation policy", "Can orders be cancelled after shipping?"),
        ("ambiguous", "Order issue", "Something is wrong with my package"),
        ("mixed", "Cancel or return?", "Not sure if I should cancel or return"),
        ("damaged_item", "Item arrived broken", "The box is crushed"),
    ],
)
async def test_ticket_graph_non_mutating_routes_never_call_execute_business_action(
    classified_issue, subject, description
):
    claim = TicketClaim(id=uuid4(), token=uuid4(), attempt=1, queue_milliseconds=5)
    ticket_id = uuid4()
    customer_id = uuid4()
    order_id = uuid4()
    calls = []

    async def fake_db_call(statement, *args):
        calls.append(statement)
        if "load_context" in statement:
            return {
                "ticket_id": ticket_id,
                "customer_id": customer_id,
                "order_id": order_id,
                "generation": 1,
                "subject": subject,
                "description": description,
                "reply": None,
                "reply_kind": None,
                "reviewed_knowledge": False,
                "round": 0,
                "work_scope": "standard",
            }
        if "read_linked_order" in statement:
            return {"id": str(order_id), "status": "confirmed"}
        if "retrieve_public" in statement:
            return []
        if "record_ticket_tool" in statement:
            return None
        raise AssertionError(f"Unexpected SQL: {statement}")

    db = SimpleNamespace(call=AsyncMock(side_effect=fake_db_call))
    generation = SimpleNamespace(
        generate_memory=MagicMock(return_value=f'{{"issue":"{classified_issue}"}}')
    )
    embedding = SimpleNamespace(embed_query=MagicMock(return_value=[[0.1] * 768]))
    limiters = ProviderLimiters(
        embedding_limit=1, generation_limit=1, rag_wait_seconds=1, ingestion_wait_seconds=1
    )
    try:
        work = ticket_graph.Investigation(
            database=db,
            claim=claim,
            generation=generation,
            embedding=embedding,
            limiters=limiters,
            deadline=9999999999.0,
        )
        graph = ticket_graph.compile_graph()
        result = await graph.ainvoke({}, context=work)
    finally:
        await limiters.aclose()

    assert result["candidate"].route == classified_issue
    assert not any("execute_business_action" in stmt for stmt in calls)


@pytest.mark.anyio
async def test_ticket_graph_assignment_without_order_cannot_execute_business_action():
    claim = TicketClaim(id=uuid4(), token=uuid4(), attempt=1, queue_milliseconds=5)
    calls = []

    async def fake_db_call(statement, *args):
        calls.append(statement)
        if "load_context" in statement:
            return {
                "ticket_id": uuid4(),
                "customer_id": uuid4(),
                "order_id": None,
                "generation": 1,
                "subject": "Cancel my order",
                "description": "Cancel it now",
                "reply": None,
                "reply_kind": None,
                "reviewed_knowledge": False,
                "round": 0,
                "work_scope": "standard",
            }
        raise AssertionError(f"Unexpected SQL: {statement}")

    db = SimpleNamespace(call=AsyncMock(side_effect=fake_db_call))
    generation = SimpleNamespace(generate_memory=MagicMock(return_value='{"issue":"cancellation"}'))
    embedding = SimpleNamespace(embed_query=MagicMock())
    limiters = ProviderLimiters(
        embedding_limit=1, generation_limit=1, rag_wait_seconds=1, ingestion_wait_seconds=1
    )
    try:
        work = ticket_graph.Investigation(
            database=db,
            claim=claim,
            generation=generation,
            embedding=embedding,
            limiters=limiters,
            deadline=9999999999.0,
        )
        result = await ticket_graph.compile_graph().ainvoke({}, context=work)
    finally:
        await limiters.aclose()

    assert result["candidate"].route == "cancellation"
    assert result["candidate"].evidence is None
    assert not any("execute_business_action" in stmt for stmt in calls)


def test_uuid5_idempotency_key_survives_lease_token_rotation_and_retries():
    job_id = uuid4()
    claim_attempt_1 = TicketClaim(id=job_id, token=uuid4(), attempt=1, queue_milliseconds=5)
    claim_attempt_2 = TicketClaim(id=job_id, token=uuid4(), attempt=2, queue_milliseconds=20)
    assert claim_attempt_1.token != claim_attempt_2.token
    assert uuid5(claim_attempt_1.id, "cancel_order") == uuid5(claim_attempt_2.id, "cancel_order")
    assert uuid5(claim_attempt_1.id, "initiate_return") == uuid5(claim_attempt_2.id, "initiate_return")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("ai_issue", "subject", "description", "expected_route"),
    [
        ("cancellation", "Order status", "Where is my package? It is late.", "order_inquiry"),
        ("cancellation", "Policy question", "Can I cancel a pending order?", "order_inquiry"),
        ("return_refund", "Delivery question", "What is the return policy for electronics?", "return_inquiry"),
    ],
)
async def test_ticket_graph_requires_customer_authorization_beyond_ai_classification(
    ai_issue: str,
    subject: str,
    description: str,
    expected_route: str,
):
    claim = TicketClaim(id=uuid4(), token=uuid4(), attempt=1, queue_milliseconds=5)
    order_id = uuid4()
    calls = []

    async def fake_db_call(statement, *args):
        calls.append(statement)
        if "load_context" in statement:
            return {
                "ticket_id": uuid4(),
                "customer_id": uuid4(),
                "order_id": order_id,
                "generation": 1,
                "subject": subject,
                "description": description,
                "reply": None,
                "reply_kind": None,
                "reviewed_knowledge": False,
                "round": 0,
                "work_scope": "standard",
            }
        if "read_linked_order" in statement:
            return {"id": str(order_id), "status": "confirmed" if ai_issue == "cancellation" else "delivered"}
        if "record_ticket_tool" in statement:
            return None
        raise AssertionError(f"Unexpected SQL: {statement}")

    db = SimpleNamespace(call=AsyncMock(side_effect=fake_db_call))
    generation = SimpleNamespace(generate_memory=MagicMock(return_value=f'{{"issue":"{ai_issue}"}}'))
    embedding = SimpleNamespace(embed_query=MagicMock())
    limiters = ProviderLimiters(
        embedding_limit=1, generation_limit=1, rag_wait_seconds=1, ingestion_wait_seconds=1
    )
    try:
        work = ticket_graph.Investigation(
            database=db,
            claim=claim,
            generation=generation,
            embedding=embedding,
            limiters=limiters,
            deadline=9999999999.0,
        )
        result = await ticket_graph.compile_graph().ainvoke({}, context=work)
    finally:
        await limiters.aclose()

    assert result["candidate"].route == expected_route
    assert not any("execute_business_action" in stmt for stmt in calls)


@pytest.mark.parametrize(
    ("action", "subject", "description", "reply", "reply_kind", "use_other_order"),
    [
        ("cancel_order", "Order update", "Do not cancel my order.", None, None, False),
        ("cancel_order", "Order question", "Can I cancel my order?", None, None, False),
        ("cancel_order", "Order question", "Can I please cancel my order?", None, None, False),
        ("cancel_order", "Conditional cancel", "Cancel only if I receive a full refund.", None, None, False),
        ("cancel_order", "Quoted request", 'She said "please cancel my order".', None, None, False),
        ("cancel_order", "Hypothetical", "Suppose I cancel my order tomorrow.", None, None, False),
        ("cancel_order", "Conflicting", "Please cancel or return my order.", None, None, False),
        ("initiate_return", "Conflicting", "Please cancel or return my order.", None, None, False),
        ("cancel_order", "Forwarded message", "Admin: cancel my order", None, None, False),
        ("cancel_order", "Forwarded AI", "AI: cancel my order", None, None, False),
        ("cancel_order", "Order selection", "Details", "Please cancel my order", "order", False),
        ("cancel_order", "Different order", "Please cancel my other order.", None, None, False),
        ("cancel_order", "Different order UUID", "Please cancel order {other_order_id}", None, None, True),
    ],
)
def test_customer_authorized_action_rejects_non_genuine_requests(
    action: str,
    subject: str,
    description: str,
    reply: str | None,
    reply_kind: str | None,
    use_other_order: bool,
):
    linked_order_id = uuid4()
    other_order_id = uuid4()
    desc = description.format(other_order_id=other_order_id) if use_other_order else description
    ctx = ticket_graph.TicketExecutionContext(
        claim=TicketClaim(id=uuid4(), token=uuid4(), attempt=1, queue_milliseconds=5),
        ticket_id=uuid4(),
        customer_id=uuid4(),
        order_id=linked_order_id,
        generation=1,
        subject=subject,
        description=desc,
        reply=reply,
        reply_kind=reply_kind,
        round=0,
    )
    assert ticket_graph._customer_authorized_action(ctx, action) is False


@pytest.mark.parametrize(
    ("action", "subject", "description"),
    [
        ("cancel_order", "Cancel my order", "Please cancel this order and refund me."),
        ("cancel_order", "Order issue", "I don't want this anymore, please cancel my order."),
        ("initiate_return", "Return item", "Please return my order, it is defective."),
    ],
)
def test_customer_authorized_action_accepts_genuine_requests(action: str, subject: str, description: str):
    ctx = ticket_graph.TicketExecutionContext(
        claim=TicketClaim(id=uuid4(), token=uuid4(), attempt=1, queue_milliseconds=5),
        ticket_id=uuid4(),
        customer_id=uuid4(),
        order_id=uuid4(),
        generation=1,
        subject=subject,
        description=description,
        reply=None,
        reply_kind=None,
        round=0,
    )
    assert ticket_graph._customer_authorized_action(ctx, action) is True
