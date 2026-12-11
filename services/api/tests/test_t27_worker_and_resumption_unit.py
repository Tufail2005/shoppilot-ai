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
