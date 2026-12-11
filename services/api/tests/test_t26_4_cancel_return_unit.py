import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
import uuid

import pytest

from app.schemas.request_plan import (
    CancelOrderParams,
    EntityTarget,
    InitiateReturnParams,
    RequestPlan,
)
from app.services import chat_graph, chat_tools, confirmations as confirmations_service, plan_resolver
from app.services.ai_context import AICapability, AIContext, AIExecutionMode
from app.services.structured_planner import PLANNER_INSTRUCTION


def _customer_context(customer_id: uuid.UUID, conversation_id: uuid.UUID) -> AIContext:
    return AIContext(
        customer_id=customer_id,
        conversation_id=conversation_id,
        ticket_id=None,
        correlation_id=str(uuid.uuid4()),
        mode=AIExecutionMode.CUSTOMER_REQUEST,
        capabilities=frozenset(
            {
                AICapability.SEARCH_PRODUCTS,
                AICapability.READ_ORDER,
                AICapability.READ_TICKET,
                AICapability.READ_PUBLIC_KNOWLEDGE,
                AICapability.CREATE_TICKET,
            }
        ),
    )


def test_default_confirmation_registry_enables_cancel_and_return_with_verifiers():
    assert {"prepare_order", "cancel_order", "initiate_return"} <= chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS
    for op in ("create_order", "cancel_order", "initiate_return"):
        assert op in chat_graph.DEFAULT_CONFIRMATION_HANDLERS
        assert op in chat_graph.DEFAULT_CONFIRMATION_RECEIPT_VERIFIERS
    assert "simulate_payment" not in chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS
    assert "simulate_payment" not in chat_graph.DEFAULT_CONFIRMATION_HANDLERS


def test_create_order_state_version_tracks_price_and_currency():
    pid = uuid.uuid4()
    items = [{"product_id": str(pid), "quantity": 2}]
    v1 = confirmations_service.compute_products_state_version(
        items, {pid: {"id": pid, "price": Decimal("790.00"), "currency": "INR"}}
    )
    v2 = confirmations_service.compute_products_state_version(
        items, {pid: {"id": pid, "price": Decimal("850.00"), "currency": "INR"}}
    )
    v3 = confirmations_service.compute_products_state_version(
        items, {pid: {"id": pid, "price": Decimal("790.00"), "currency": "USD"}}
    )
    assert v1 != v2
    assert v1 != v3


def test_verify_outcome_requires_domain_receipt_when_enforced(monkeypatch):
    cust = uuid.uuid4()
    conv = uuid.uuid4()
    conf_id = uuid.uuid4()
    req_id = uuid.uuid4()

    async def _fake_role(_cursor, *, user_id):
        return "customer"

    async def _fake_verify(_cursor, **_kwargs):
        return {
            "id": conf_id,
            "customer_id": cust,
            "conversation_id": conv,
            "user_message_id": uuid.uuid4(),
            "response_message_id": uuid.uuid4(),
            "operation_type": "cancel_order",
            "target_resource_id": uuid.uuid4(),
            "parameters_json": {},
            "parameters_hash": b"\x00" * 32,
            "expected_state_version": "order:pending:100.00:INR:none:0:none:none",
            "status": "executed",
            "expires_at": datetime.now(timezone.utc),
            "consumed_at": datetime.now(timezone.utc),
            "client_request_id": req_id,
            "created_at": datetime.now(timezone.utc),
            "audit_verified": True,
        }

    monkeypatch.setattr(confirmations_service.auth_service, "get_user_role", _fake_role)
    monkeypatch.setattr(confirmations_service.confirmations_repository, "verify_confirmation_outcome", _fake_verify)

    with pytest.raises(confirmations_service.ConfirmationVerificationError):
        asyncio.run(
            confirmations_service.verify_outcome(
                object(),
                customer_id=cust,
                conversation_id=conv,
                confirmation_id=conf_id,
                client_request_id=req_id,
                receipt_verifier=None,
                require_domain_receipt=True,
            )
        )


def test_plan_resolver_cancel_order_preparation_and_status_rejection(monkeypatch):
    cust = uuid.uuid4()
    conv = uuid.uuid4()
    order_id = uuid.uuid4()
    ctx = _customer_context(cust, conv)
    res_ctx = plan_resolver.PlanResolutionContext(question=f"Cancel order {order_id}")

    async def _fake_assert(_cursor, **_kwargs):
        return {"id": order_id, "customer_id": cust, "status": "confirmed"}

    monkeypatch.setattr(plan_resolver.ownership, "assert_can_access_order", _fake_assert)

    plan = RequestPlan(
        intent="order",
        operation="cancel_order",
        entity=EntityTarget(type="order", selector="id", id=str(order_id)),
        parameters=CancelOrderParams(reason="Changed mind"),
    )

    # 1. Paid confirmed order > INR 500 -> requires admin approval proposal
    async def _state_paid_high(_cursor, **_kwargs):
        return {
            "id": order_id,
            "customer_id": cust,
            "status": "confirmed",
            "total": Decimal("1200.00"),
            "currency": "INR",
            "latest_payment_status": "succeeded",
        }

    monkeypatch.setattr(plan_resolver.confirmations_repository, "get_authoritative_order_state", _state_paid_high)
    res = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=plan,
            context=ctx,
            resolution_context=res_ctx,
            enabled_confirmation_operations=frozenset({"cancel_order"}),
        )
    )
    assert res.status == "prepare_confirmation"
    assert res.execution.display_details["requires_admin_approval"] is True
    text = chat_graph._format_confirmation_proposal(res.execution, {"id": uuid.uuid4()})
    assert "administrator approval" in text.lower()
    assert "is settled" not in text.lower()

    # 2. Shipped order -> rejected without proposal
    async def _state_shipped(_cursor, **_kwargs):
        return {
            "id": order_id,
            "customer_id": cust,
            "status": "shipped",
            "total": Decimal("400.00"),
            "currency": "INR",
            "latest_payment_status": "succeeded",
        }

    monkeypatch.setattr(plan_resolver.confirmations_repository, "get_authoritative_order_state", _state_shipped)
    rejected = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=plan,
            context=ctx,
            resolution_context=res_ctx,
            enabled_confirmation_operations=frozenset({"cancel_order"}),
        )
    )
    assert rejected.status == "resource_unavailable"
    assert "shipped" in rejected.message.lower()


def test_plan_resolver_initiate_return_preparation_and_eligibility_rejection(monkeypatch):
    cust = uuid.uuid4()
    conv = uuid.uuid4()
    order_id = uuid.uuid4()
    ctx = _customer_context(cust, conv)
    res_ctx = plan_resolver.PlanResolutionContext(question=f"Return order {order_id} because it arrived damaged")

    async def _fake_assert(_cursor, **_kwargs):
        return {"id": order_id, "customer_id": cust, "status": "delivered"}

    monkeypatch.setattr(plan_resolver.ownership, "assert_can_access_order", _fake_assert)

    plan = RequestPlan(
        intent="refund",
        operation="initiate_return",
        entity=EntityTarget(type="order", selector="id", id=str(order_id)),
        parameters=InitiateReturnParams(reason="Arrived damaged"),
    )

    async def _eligible(_cursor, **_kwargs):
        return {
            "eligible": True,
            "reason_code": "eligible",
            "order_status": "delivered",
            "total": Decimal("350.00"),
            "currency": "INR",
            "delivered_at": datetime.now(timezone.utc),
            "window_days": 30,
            "return_deadline_date": date.today(),
            "auto_approval_limit": Decimal("500.00"),
            "requires_admin_approval": False,
        }

    monkeypatch.setattr(plan_resolver.returns_repository, "preview_order_return_eligibility", _eligible)
    res = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=plan,
            context=ctx,
            resolution_context=res_ctx,
            enabled_confirmation_operations=frozenset({"initiate_return"}),
        )
    )
    assert res.status == "prepare_confirmation"
    proposal_text = chat_graph._format_confirmation_proposal(res.execution, {"id": uuid.uuid4()})
    assert "pending inspection" in proposal_text.lower()
    assert "restocked" in proposal_text.lower()  # "only restocked after administrator inspection"

    # Expired window -> rejected cleanly
    async def _expired(_cursor, **_kwargs):
        return {
            "eligible": False,
            "reason_code": "return_window_expired",
            "order_status": "delivered",
            "total": Decimal("350.00"),
            "currency": "INR",
            "delivered_at": datetime.now(timezone.utc),
            "window_days": 30,
            "return_deadline_date": date.today(),
            "auto_approval_limit": Decimal("500.00"),
            "requires_admin_approval": False,
        }

    monkeypatch.setattr(plan_resolver.returns_repository, "preview_order_return_eligibility", _expired)
    rejected = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=plan,
            context=ctx,
            resolution_context=res_ctx,
            enabled_confirmation_operations=frozenset({"initiate_return"}),
        )
    )
    assert rejected.status == "resource_unavailable"
    assert "expired" in rejected.message.lower()


def test_l16_cancellation_intent_preserved_and_simulate_payment_blocked():
    assert "never downgrade a cancellation request into get_order" in PLANNER_INSTRUCTION.lower()
    cust = uuid.uuid4()
    conv = uuid.uuid4()
    ctx = _customer_context(cust, conv)
    res_pay = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=RequestPlan(
                intent="payment",
                operation="simulate_payment",
                entity=EntityTarget(type="order", selector="latest"),
            ),
            context=ctx,
            resolution_context=plan_resolver.PlanResolutionContext(question="Pay for my latest order"),
            enabled_confirmation_operations=chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS,
        )
    )
    assert res_pay.status == "unsupported"


def test_format_verified_receipt_distinguishes_all_outcomes():
    oid = str(uuid.uuid4())
    rid = str(uuid.uuid4())
    eid = str(uuid.uuid4())

    unpaid = chat_graph._format_verified_receipt({
        "operation_type": "cancel_order",
        "domain_receipt": {
            "order_id": oid,
            "status": "cancelled",
            "stock_restored": True,
            "refund_decision_id": None,
        },
    })
    assert "unpaid" in unpaid.lower()
    assert "no refund" in unpaid.lower()

    settled_cancel = chat_graph._format_verified_receipt({
        "operation_type": "cancel_order",
        "domain_receipt": {
            "order_id": oid,
            "status": "refunded",
            "stock_restored": True,
            "refund_decision_id": str(uuid.uuid4()),
            "refund_amount": "400.00",
            "refund_currency": "INR",
            "refund_disposition": "internally_approved",
            "refund_settlement": "settled",
            "settlement_ref": "SIM-REF-1",
        },
    })
    assert "settled" in settled_cancel.lower()
    assert "SIM-REF-1" in settled_cancel

    pending_cancel = chat_graph._format_verified_receipt({
        "operation_type": "cancel_order",
        "domain_receipt": {
            "order_id": oid,
            "status": "cancelled",
            "stock_restored": True,
            "refund_decision_id": str(uuid.uuid4()),
            "refund_amount": "1200.00",
            "refund_currency": "INR",
            "refund_disposition": "pending_review",
            "refund_settlement": "not_settled",
            "escalation_id": eid,
        },
    })
    assert "awaiting administrator approval" in pending_cancel.lower()
    assert eid in pending_cancel

    ret_pending = chat_graph._format_verified_receipt({
        "operation_type": "initiate_return",
        "domain_receipt": {
            "return_id": rid,
            "return_status": "requested",
            "inventory_disposition": "pending_inspection",
            "order_id": oid,
            "status": "delivered",
            "refund_amount": "1200.00",
            "refund_currency": "INR",
            "refund_disposition": "pending_review",
            "refund_settlement": "not_settled",
            "escalation_id": eid,
        },
    })
    assert "pending inspection" in ret_pending.lower()
    assert "awaiting administrator approval" in ret_pending.lower()
    assert "restocked" not in ret_pending.lower()
