"""Phase 26 (T-26.3) offline unit tests for confirmed AI-assisted order creation."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock

from app.services import ai_context, chat_graph, plan_resolver
from app.services.ai_context import AIContext, AIExecutionMode


def _make_auth(customer_id: uuid.UUID, conversation_id: uuid.UUID) -> AIContext:
    return AIContext(
        mode=AIExecutionMode.CUSTOMER_REQUEST,
        customer_id=customer_id,
        ticket_id=None,
        conversation_id=conversation_id,
        capabilities=ai_context._MODE_CAPABILITIES[AIExecutionMode.CUSTOMER_REQUEST],
        correlation_id="test-t26-3-unit",
    )


def test_prepare_order_resolves_authoritative_price_and_rejects_insufficient_stock(monkeypatch):
    customer_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    product_id = uuid.uuid4()
    ctx = _make_auth(customer_id, conversation_id)

    monkeypatch.setattr(plan_resolver.ownership, "commerce_owner", AsyncMock(return_value=customer_id))
    monkeypatch.setattr(
        plan_resolver.products,
        "get_product_by_id",
        AsyncMock(
            return_value={
                "id": product_id,
                "name": "Quiet Kettle",
                "sku": "SHP-KTL-001",
                "price": Decimal("450.00"),
                "currency": "INR",
                "stock": 2,
            }
        ),
    )

    plan_ok = plan_resolver.RequestPlan.model_validate(
        {
            "intent": "purchase",
            "operation": "prepare_order",
            "entity": {"type": "product", "selector": "id", "id": str(product_id)},
            "parameters": {"quantity": 2},
        }
    )
    res_ctx = plan_resolver.PlanResolutionContext(question=f"Buy 2 of {product_id}")

    res_ok = asyncio.run(
        plan_resolver.validate_and_resolve(
            None,  # type: ignore[arg-type]
            plan=plan_ok,
            context=ctx,
            resolution_context=res_ctx,
            enabled_confirmation_operations=chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS,
        )
    )
    assert res_ok.status == "prepare_confirmation"
    assert isinstance(res_ok.execution, plan_resolver.ResolvedConfirmationProposal)
    assert res_ok.execution.operation_type == "create_order"
    assert res_ok.execution.parameters == {"items": [{"product_id": str(product_id), "quantity": 2}]}
    assert res_ok.execution.display_details["unit_price"] == "450.00"
    assert res_ok.execution.display_details["total"] == "900.00"
    assert res_ok.execution.display_details["currency"] == "INR"

    proposal_text = chat_graph._format_confirmation_proposal(
        res_ok.execution,
        {"id": uuid.uuid4()},
    )
    assert "Quiet Kettle" in proposal_text
    assert "INR 450.00" in proposal_text
    assert "INR 900.00" in proposal_text

    # Insufficient stock -> resource_unavailable
    plan_too_many = plan_resolver.RequestPlan.model_validate(
        {
            "intent": "purchase",
            "operation": "prepare_order",
            "entity": {"type": "product", "selector": "id", "id": str(product_id)},
            "parameters": {"quantity": 5},
        }
    )
    res_low = asyncio.run(
        plan_resolver.validate_and_resolve(
            None,  # type: ignore[arg-type]
            plan=plan_too_many,
            context=ctx,
            resolution_context=res_ctx,
            enabled_confirmation_operations=chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS,
        )
    )
    assert res_low.status == "resource_unavailable"
    assert "Available: 2" in (res_low.message or "")


def test_format_verified_create_order_receipt_includes_payment_handoff_link():
    order_id = uuid.uuid4()
    text = chat_graph._format_verified_receipt(
        {
            "id": uuid.uuid4(),
            "operation_type": "create_order",
            "client_request_id": uuid.uuid4(),
            "domain_receipt": {
                "order_id": str(order_id),
                "total": "900.00",
                "currency": "INR",
                "status": "pending",
            },
        }
    )
    assert str(order_id) in text
    assert f"/orders/{order_id}" in text
    assert "INR 900.00" in text
    assert "pending" in text
