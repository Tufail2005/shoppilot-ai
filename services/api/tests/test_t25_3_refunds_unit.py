"""Offline unit tests for T-25.3 deterministic refund settlement and escalation review."""

from decimal import Decimal
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from psycopg import errors

from app.schemas.escalations import DecisionRefundOut, EscalationDecisionOut, EscalationQueueItemOut
from app.services import escalations as escalations_service
from app.services import refunds as refunds_service


def test_settle_refund_rejects_missing_or_unauthorized_role(monkeypatch):
    monkeypatch.setattr(refunds_service.auth_service, "get_user_role", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(refunds_service.settle_refund(AsyncMock(), actor_id=uuid4(), refund_decision_id=uuid4()))
    assert exc.value.status_code == 403

    monkeypatch.setattr(refunds_service.auth_service, "get_user_role", AsyncMock(return_value="unknown"))
    with pytest.raises(HTTPException) as exc2:
        asyncio.run(refunds_service.settle_refund(AsyncMock(), actor_id=uuid4(), refund_decision_id=uuid4()))
    assert exc2.value.status_code == 403


def test_settle_refund_maps_sql_errors_deterministically(monkeypatch):
    monkeypatch.setattr(refunds_service.auth_service, "get_user_role", AsyncMock(return_value="admin"))

    for err, expected_code in [
        (errors.InsufficientPrivilege("denied"), 403),
        (errors.NoDataFound("missing"), 404),
        (errors.CheckViolation("Refund decision is not approved for settlement"), 409),
        (errors.CheckViolation("Refund settlement exceeds authoritative refundable balance"), 409),
        (errors.CheckViolation("Refund currency does not match order currency"), 409),
        (errors.UniqueViolation("conflict"), 409),
        (errors.InvalidParameterValue("bad"), 422),
    ]:
        monkeypatch.setattr(
            refunds_service.refunds_repository,
            "settle_refund_decision",
            AsyncMock(side_effect=err),
        )
        with pytest.raises(HTTPException) as exc:
            asyncio.run(refunds_service.settle_refund(AsyncMock(), actor_id=uuid4(), refund_decision_id=uuid4()))
        assert exc.value.status_code == expected_code


def test_reconcile_unsettled_refunds_requires_admin(monkeypatch):
    monkeypatch.setattr(refunds_service.auth_service, "get_user_role", AsyncMock(return_value="customer"))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(refunds_service.reconcile_unsettled_refunds(AsyncMock(), actor_id=uuid4()))
    assert exc.value.status_code == 403


def test_evaluate_review_commerce_cancellation_blocks_reject_action():
    oid = uuid4()
    did = uuid4()
    facts = {
        "scope": "commerce",
        "type": "refund_decision",
        "status": "pending",
        "proposal_is_object": True,
        "proposal_bytes": 120,
        "proposed_required_decision": "refund_decision",
        "proposed_reason": "above_limit",
        "proposed_order_id": str(oid),
        "decision_id": str(did),
        "decision_source_type": "order_cancellation",
        "decision_order_id": str(oid),
        "decision_currency": "INR",
        "decision_disposition": "pending_review",
        "settlement": "not_settled",
        "calculated_amount": "850.00",
        "reserved_amount": "0.00",
        "order_status": "cancelled",
        "financial_mode_enabled": True,
    }
    review = escalations_service.evaluate_review(facts)
    assert review["state"] == "actionable"
    assert review["actions"] == ["approve"]
    assert "reject" not in review["actions"]
    assert review["financial_execution_available"] is True


def test_evaluate_review_commerce_return_allows_approve_and_reject():
    oid = uuid4()
    did = uuid4()
    facts = {
        "scope": "commerce",
        "type": "refund_decision",
        "status": "pending",
        "proposal_is_object": True,
        "proposal_bytes": 120,
        "proposed_required_decision": "refund_decision",
        "proposed_reason": "above_limit",
        "proposed_order_id": str(oid),
        "decision_id": str(did),
        "decision_source_type": "order_return",
        "decision_order_id": str(oid),
        "decision_currency": "USD",
        "decision_disposition": "pending_review",
        "settlement": "not_settled",
        "calculated_amount": "120.00",
        "reserved_amount": "0.00",
        "order_status": "delivered",
        "return_status": "requested",
        "financial_mode_enabled": True,
    }
    review = escalations_service.evaluate_review(facts)
    assert review["state"] == "actionable"
    assert review["actions"] == ["approve", "reject"]
    assert review["order_id"] == oid


def test_commerce_escalation_schemas_validate_inr_settled_without_message():
    out = EscalationDecisionOut(
        decision_id=uuid4(),
        escalation_id=uuid4(),
        action="approve",
        outcome="approved",
        status="approved",
        client_request_id=uuid4(),
        fingerprint="a" * 64,
        replayed=False,
        reason_present=False,
        decided_at="2026-12-10T10:00:00Z",
        refund=DecisionRefundOut(
            decision_id=uuid4(),
            disposition="internally_approved",
            reason="human_approved",
            currency="INR",
            calculated_amount="850.00",
            reserved_amount="850.00",
            settlement="settled",
            settled_at="2026-12-10T10:00:01Z",
            settlement_ref="SIM-REF-123",
        ),
        message=None,
    )
    assert out.refund is not None
    assert out.refund.currency == "INR"
    assert out.refund.settlement == "settled"
    assert out.message is None

    q = EscalationQueueItemOut(
        id=uuid4(),
        scope="commerce",
        type="refund_decision",
        status="pending",
        ticket_id=None,
        ticket_status=None,
        order_id=uuid4(),
        source_type="order_cancellation",
        reason="above_limit",
        review_state="actionable",
        actions=["approve"],
        created_at="2026-12-10T10:00:00Z",
        resolved_at=None,
    )
    assert q.scope == "commerce"
    assert q.actions == ["approve"]
