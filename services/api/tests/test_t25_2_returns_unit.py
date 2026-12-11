"""Offline unit tests for Phase 25 (T-25.2) deterministic return initiation."""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.schemas.orders import OrderReturnIn
from app.services import chat_tools
from app.services import returns as returns_service


def test_order_return_schema_rejects_injected_fields_and_invalid_reason():
    req_id = str(uuid.uuid4())
    valid = OrderReturnIn.model_validate({"client_request_id": req_id, "reason": "  Damaged item  "})
    assert str(valid.client_request_id) == req_id
    assert valid.reason == "Damaged item"

    for injected_field, val in (
        ("customer_id", str(uuid.uuid4())),
        ("user_id", str(uuid.uuid4())),
        ("role", "admin"),
        ("amount", "10.00"),
        ("refund_amount", "10.00"),
        ("currency", "INR"),
        ("approval", True),
        ("disposition", "internally_approved"),
        ("settlement", "settled"),
        ("inventory_disposition", "restocked"),
        ("order_status", "refunded"),
        ("status", "approved"),
        ("restocked_at", "2026-12-10T00:00:00Z"),
        ("ticket_id", str(uuid.uuid4())),
    ):
        with pytest.raises(ValidationError):
            OrderReturnIn.model_validate(
                {"client_request_id": req_id, "reason": "Damaged item", injected_field: val}
            )

    for bad_payload in (
        {"client_request_id": req_id},
        {"reason": "Damaged item"},
        {"client_request_id": req_id, "reason": ""},
        {"client_request_id": req_id, "reason": "   "},
        {"client_request_id": req_id, "reason": "x" * 1001},
    ):
        with pytest.raises(ValidationError):
            OrderReturnIn.model_validate(bad_payload)


def test_return_fingerprint_is_deterministic_and_bound():
    oid1 = uuid.uuid4()
    oid2 = uuid.uuid4()
    fp1 = returns_service.return_request_fingerprint(order_id=oid1, reason="Wrong size")
    fp1_again = returns_service.return_request_fingerprint(order_id=oid1, reason="Wrong size")
    fp_diff_reason = returns_service.return_request_fingerprint(order_id=oid1, reason="Defective")
    fp_diff_order = returns_service.return_request_fingerprint(order_id=oid2, reason="Wrong size")

    assert len(fp1) == 32
    assert fp1 == fp1_again
    assert fp1 != fp_diff_reason
    assert fp1 != fp_diff_order


def test_no_ai_return_tool_exposed():
    assert "initiate_return" not in chat_tools.REGISTRY
    assert "return_order" not in chat_tools.REGISTRY


def test_initiate_return_rejects_non_customer_role():
    cursor = AsyncMock()
    with patch("app.services.returns.auth_service.get_user_role", AsyncMock(return_value="admin")):
        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                returns_service.initiate_return(
                    cursor,
                    user_id=uuid.uuid4(),
                    order_id=uuid.uuid4(),
                    client_request_id=uuid.uuid4(),
                    reason="Damaged item",
                )
            )
    assert exc_info.value.status_code == 403
