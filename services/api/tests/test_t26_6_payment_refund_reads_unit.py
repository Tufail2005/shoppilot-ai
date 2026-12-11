"""Offline unit tests for T-26.6 payment and refund status AI read tools."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from app.schemas import chat_tools as schema
from app.schemas.request_plan import EXECUTABLE_CHAT_OPERATIONS, EmptyParameters, EntityTarget, RequestPlan
from app.services import chat_graph, chat_synthesis, chat_tools, plan_resolver
from app.services.ai_context import AICapability, AIContext, AIExecutionMode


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


def test_get_refund_status_is_executable_and_registered():
    assert "get_refund_status" in EXECUTABLE_CHAT_OPERATIONS
    assert chat_tools.Tool.GET_REFUND_STATUS in chat_tools.REGISTRY
    defn = chat_tools.REGISTRY[chat_tools.Tool.GET_REFUND_STATUS]
    assert defn.entry == "chat"
    assert defn.intent == "refund"
    assert defn.capability is AICapability.READ_ORDER


def test_resolve_order_payment_status_variants(monkeypatch):
    cust = uuid.uuid4()
    oid = uuid.uuid4()

    async def _run_case(payments_list, order_status, expires_at):
        async def _fake_list(_cursor, *, order_id, customer_id, limit):
            return payments_list

        monkeypatch.setattr(chat_tools.payments_repository, "list_order_payments", _fake_list)
        return await chat_tools._resolve_order_payment_status(
            object(),
            customer_id=cust,
            order_row={"id": oid, "status": order_status, "expires_at": expires_at},
        )

    now = datetime.now(timezone.utc)
    assert asyncio.run(_run_case([], "pending", now + timedelta(minutes=15))) == "pending"
    assert asyncio.run(_run_case([], "pending", now - timedelta(minutes=1))) == "expired"
    assert asyncio.run(_run_case([{"status": "succeeded"}], "confirmed", now)) == "succeeded"
    assert asyncio.run(_run_case([{"status": "failed"}], "pending", now + timedelta(minutes=15))) == "failed"
    assert asyncio.run(_run_case([{"status": "pending"}], "cancelled", now)) == "expired"
    assert asyncio.run(_run_case([], "cancelled", now)) is None


def test_plan_resolver_routes_get_refund_status(monkeypatch):
    cust = uuid.uuid4()
    conv = uuid.uuid4()
    oid = uuid.uuid4()

    async def _fake_prev(_cursor, _ctx, _res_ctx):
        return None

    async def _fake_target(_cursor, **_kwargs):
        return oid, None

    monkeypatch.setattr(plan_resolver, "_load_previous_reference", _fake_prev)
    monkeypatch.setattr(plan_resolver, "_resolve_entity_target", _fake_target)

    plan = RequestPlan(
        intent="refund",
        operation="get_refund_status",
        entity=EntityTarget(type="order", selector="latest"),
        parameters=EmptyParameters(),
    )
    res = asyncio.run(
        plan_resolver.validate_and_resolve(
            object(),
            plan=plan,
            context=_customer_context(cust, conv),
            resolution_context=plan_resolver.PlanResolutionContext(question="What is the status of my refund?"),
            enabled_confirmation_operations=chat_graph.DEFAULT_ENABLED_CONFIRMATION_OPERATIONS,
        )
    )
    assert res.status == "resolved"
    assert isinstance(res.execution, plan_resolver.ResolvedToolExecution)
    assert res.execution.tool is chat_tools.Tool.GET_REFUND_STATUS
    assert res.execution.resolved_entity_id == oid


def test_deterministic_fallback_payment_and_refund_status():
    oid = uuid.uuid4()
    now = datetime.now(timezone.utc)

    order_detail = schema.OrderDetail(
        id=oid,
        status="confirmed",
        total=Decimal("450.00"),
        currency="INR",
        created_at=now,
        items=(),
        has_more_items=False,
        payment_status="succeeded",
    )
    resp_order = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_ORDER,
        result=schema.Success(outcome="ok", payload=order_detail),
        evidence=chat_tools.Evidence(orders=(oid,)),
    )
    reply_pay = chat_synthesis.deterministic_fallback(resp_order, "Did my payment go through?")
    assert "succeeded" in reply_pay
    assert "confirmed" in reply_pay

    refund_pending = schema.RefundStatus(
        order_id=oid,
        order_status="cancelled",
        payment_status="succeeded",
        has_refund_decision=True,
        refund_amount=Decimal("1200.00"),
        currency="INR",
        disposition="pending_review",
        settlement="not_settled",
        escalation_status="open",
        source_type="order_cancellation",
    )
    resp_ref = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_REFUND_STATUS,
        result=schema.Success(outcome="ok", payload=refund_pending),
        evidence=chat_tools.Evidence(orders=(oid,)),
    )
    reply_ref = chat_synthesis.deterministic_fallback(resp_ref, "What is the status of my refund?")
    assert "awaiting administrator approval" in reply_ref
    assert "1,200" in reply_ref

    refund_settled = schema.RefundStatus(
        order_id=oid,
        order_status="refunded",
        payment_status="succeeded",
        has_refund_decision=True,
        refund_amount=Decimal("300.00"),
        currency="INR",
        disposition="internally_approved",
        settlement="settled",
        settlement_ref="REF-123",
        source_type="order_cancellation",
    )
    resp_settled = chat_tools.BusinessResponse(
        tool=chat_tools.Tool.GET_REFUND_STATUS,
        result=schema.Success(outcome="ok", payload=refund_settled),
        evidence=chat_tools.Evidence(orders=(oid,)),
    )
    reply_settled = chat_synthesis.deterministic_fallback(resp_settled, "What is the status of my refund?")
    assert "settled" in reply_settled
    assert "REF-123" in reply_settled
