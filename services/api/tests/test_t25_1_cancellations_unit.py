"""Offline unit tests for Phase 25 (T-25.1) deterministic order cancellation."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from app.schemas.orders import OrderCancelIn
from app.services import cancellations as cancellations_service
from app.services import chat_tools


def test_order_cancel_schema_rejects_injected_fields_and_blank_reason():
    req_id = str(uuid.uuid4())
    valid = OrderCancelIn.model_validate({"client_request_id": req_id, "reason": "  changed mind  "})
    assert str(valid.client_request_id) == req_id
    assert valid.reason == "changed mind"

    for injected_field, val in (
        ("customer_id", str(uuid.uuid4())),
        ("user_id", str(uuid.uuid4())),
        ("role", "admin"),
        ("refund_amount", "10.00"),
        ("amount", "10.00"),
        ("currency", "USD"),
        ("approval", True),
        ("disposition", "internally_approved"),
        ("status", "cancelled"),
        ("stock_restored", True),
    ):
        with pytest.raises(ValidationError):
            OrderCancelIn.model_validate({"client_request_id": req_id, injected_field: val})

    with pytest.raises(ValidationError):
        OrderCancelIn.model_validate({"client_request_id": req_id, "reason": "   "})

    with pytest.raises(ValidationError):
        OrderCancelIn.model_validate({"client_request_id": req_id, "reason": "x" * 501})


def test_cancellation_fingerprint_is_deterministic_and_bound():
    oid1 = uuid.uuid4()
    oid2 = uuid.uuid4()
    fp1 = cancellations_service.cancellation_request_fingerprint(order_id=oid1, reason="changed mind")
    fp1_again = cancellations_service.cancellation_request_fingerprint(order_id=oid1, reason="changed mind")
    fp_diff_reason = cancellations_service.cancellation_request_fingerprint(order_id=oid1, reason="ordered twice")
    fp_diff_order = cancellations_service.cancellation_request_fingerprint(order_id=oid2, reason="changed mind")

    assert len(fp1) == 32
    assert fp1 == fp1_again
    assert fp1 != fp_diff_reason
    assert fp1 != fp_diff_order


def test_no_ai_cancellation_tool_exposed():
    assert "cancel_order" not in chat_tools.REGISTRY
